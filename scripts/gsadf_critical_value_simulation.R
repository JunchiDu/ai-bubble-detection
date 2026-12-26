# ============================================================
# GSADF/BSADF Pipeline — SEGMENT 1 (5-year capped version)
# Critical Value Simulation + Daily BSDF/CV Export to PostgreSQL
# ============================================================

set.seed(42)

library(DBI)
library(RPostgres)
library(exuber)
library(dplyr)

DATA_DIR <- "<YOUR_PROJECT_ROOT>/data/process"

# ---- Window cap configuration ----
CAP_START_DATE <- as.Date("2021-08-12")
CAP_TICKERS    <- c("NVDA", "AVGO", "MU", "IXIC", "SPX", "AIQ")
# THNQ, WTAI, TRFK, CHAT, AIFD keep their own full history (already < 5yr)

# ---- 1. Database connection ----
# Credentials are never hard-coded; set these as environment variables
# before running (e.g. Sys.setenv() in a local .Renviron file, not tracked
# in version control).
con <- dbConnect(
  RPostgres::Postgres(),
  dbname = "msc_dissertation",
  host   = Sys.getenv("MSC_DISSERTATION_DB_HOST", "localhost"),
  port   = 5432,
  user   = Sys.getenv("MSC_DISSERTATION_DB_USER", "postgres"),
  password = Sys.getenv("MSC_DISSERTATION_DB_PASSWORD")
)

test_count <- dbGetQuery(con, "SELECT COUNT(*) FROM bubble_detection.log_price_panel;")
print(test_count)

# ---- 2. Read data, split by ticker, apply 5-year cap where needed ----
panel_long <- dbGetQuery(con, "
  SELECT date, ticker, log_price
  FROM bubble_detection.log_price_panel
  ORDER BY ticker, date;
")
panel_long$date <- as.Date(panel_long$date)

tickers <- unique(panel_long$ticker)
cat("Tickers found in database:\n")
print(tickers)

series_list <- list()
for (tk in tickers) {
  df <- panel_long %>% filter(ticker == tk) %>% arrange(date)
  
  # NEW: apply 5-year cap to long series only
  if (tk %in% CAP_TICKERS) {
    df <- df[df$date >= CAP_START_DATE, ]
  }
  
  series_list[[tk]] <- df
  cat(tk, ": ", nrow(df), "observations,",
      as.character(min(df$date)), "to", as.character(max(df$date)), "\n")
}

# ---- 3. Global parameters ----
NREP            <- 2000
CHECKPOINT_STEP <- 63

# ---- 4. Full BSDF series per ticker (radf() run ONCE each) ----
radf_results <- list()
minw_used    <- list()

for (tk in tickers) {
  df     <- series_list[[tk]]
  n_full <- nrow(df)
  
  r0   <- 0.01 + 1.8 / sqrt(n_full)
  minw <- floor(r0 * n_full)
  minw_used[[tk]] <- minw
  
  cat("\n", tk, ": n =", n_full, "| minw =", minw, "\n")
  
  radf_results[[tk]] <- radf(df$log_price, minw = minw)
}

# ---- 5. Checkpoint indices per ticker ----
checkpoint_indices <- list()

for (tk in tickers) {
  df     <- series_list[[tk]]
  minw   <- minw_used[[tk]]
  n_full <- nrow(df)
  
  idx <- seq(from = minw + CHECKPOINT_STEP, to = n_full, by = CHECKPOINT_STEP)
  if (length(idx) == 0 || idx[length(idx)] != n_full) idx <- c(idx, n_full)
  
  checkpoint_indices[[tk]] <- idx
  cat(tk, ":", length(idx), "checkpoints\n")
}

# ---- 6. Critical value simulation at each checkpoint (SLOW PART) ----
checkpoint_cv <- list()

for (tk in tickers) {
  df       <- series_list[[tk]]
  minw     <- minw_used[[tk]]
  idx_list <- checkpoint_indices[[tk]]
  
  cv_rows <- list()
  
  for (idx in idx_list) {
    cv_sim <- radf_mc_cv(n = idx, minw = minw, nrep = NREP)
    last_row <- cv_sim$bsadf_cv[nrow(cv_sim$bsadf_cv), ]
    
    cv_rows[[as.character(idx)]] <- data.frame(
      ticker           = tk,
      checkpoint_idx   = idx,
      checkpoint_date  = df$date[idx],
      n_at_checkpoint  = idx,
      cv_90            = last_row["90%"],
      cv_95            = last_row["95%"],
      cv_99            = last_row["99%"]
    )
    
    cat(tk, "| checkpoint", idx, "/", nrow(df), "obs — done\n")
  }
  
  checkpoint_cv[[tk]] <- do.call(rbind, cv_rows)
}

# ---- 7. Save simulation results ----
saveRDS(series_list,        file.path(DATA_DIR, "series_list_5yr.rds"))
saveRDS(radf_results,       file.path(DATA_DIR, "radf_results_5yr.rds"))
saveRDS(minw_used,          file.path(DATA_DIR, "minw_used_5yr.rds"))
saveRDS(checkpoint_indices, file.path(DATA_DIR, "checkpoint_indices_5yr.rds"))
saveRDS(checkpoint_cv,      file.path(DATA_DIR, "checkpoint_cv_5yr.rds"))

cat("\n\n========== Critical value simulation complete. Saved to .rds ==========\n")

# ---- 8. Build daily BSDF + stepwise critical value export ----
build_stepwise_cv <- function(dates_for_bsadf, cv_df) {
  cv_df <- cv_df[order(cv_df$checkpoint_date), ]
  out <- data.frame(date = dates_for_bsadf, cv_90 = NA_real_, cv_95 = NA_real_, cv_99 = NA_real_)
  for (i in seq_along(dates_for_bsadf)) {
    d <- dates_for_bsadf[i]
    valid <- cv_df[cv_df$checkpoint_date <= d, ]
    if (nrow(valid) > 0) {
      last_valid <- valid[nrow(valid), ]
      out$cv_90[i] <- last_valid$cv_90
      out$cv_95[i] <- last_valid$cv_95
      out$cv_99[i] <- last_valid$cv_99
    }
  }
  out
}

all_daily <- list()
for (tk in tickers) {
  df     <- series_list[[tk]]
  minw   <- minw_used[[tk]]
  n_full <- nrow(df)
  bsadf_vec <- radf_results[[tk]]$bsadf[, 1]
  dates_for_bsadf <- df$date[(minw + 1):n_full]
  stopifnot(length(dates_for_bsadf) == length(bsadf_vec))
  
  stepwise <- build_stepwise_cv(dates_for_bsadf, checkpoint_cv[[tk]])
  
  all_daily[[tk]] <- data.frame(
    ticker     = tk,
    date       = dates_for_bsadf,
    bsadf_stat = bsadf_vec,
    cv_90      = stepwise$cv_90,
    cv_95      = stepwise$cv_95,
    cv_99      = stepwise$cv_99
  )
}

daily_export <- do.call(rbind, all_daily)
rownames(daily_export) <- NULL

cat("Total rows:", nrow(daily_export), "\n")
print(table(daily_export$ticker))

write.csv(daily_export, file.path(DATA_DIR, "bsadf_daily_export_5yr.csv"), row.names = FALSE)
cat("Saved bsadf_daily_export_5yr.csv\n")

# ---- 9. Write daily export to PostgreSQL (overwrite the earlier 10yr version) ----
dbWriteTable(con, Id(schema = "bubble_detection", table = "bsadf_daily_series"),
             daily_export, overwrite = TRUE, row.names = FALSE)

cat("\nWritten to bubble_detection.bsadf_daily_series (overwritten with 5yr-capped version)\n")

verify <- dbGetQuery(con, "
  SELECT ticker, COUNT(*) AS n_rows, MIN(date) AS first_date, MAX(date) AS last_date
  FROM bubble_detection.bsadf_daily_series
  GROUP BY ticker ORDER BY first_date;
")
print(verify)

dbDisconnect(con)

cat("\n\n========== Segment 1 (5yr-capped) fully complete. ==========\n")