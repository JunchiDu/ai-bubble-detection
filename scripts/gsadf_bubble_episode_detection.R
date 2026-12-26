# ============================================================
# GSADF/BSADF Pipeline — SEGMENT 2
# Episode Date-Stamping (min_duration = log(T) rule, 90%/95%)
# + Daily flag_90 / flag_95 (separate 0/1 columns) for Power BI
# + Write bubble_periods, gsadf_summary, bsadf_daily_series to PostgreSQL
# ============================================================

library(DBI)
library(RPostgres)

DATA_DIR         <- "<YOUR_PROJECT_ROOT>/data/process"
DATA_DIR_RESULTS <- "<YOUR_PROJECT_ROOT>/data/results"

# ---- 1. Read Segment 1 outputs ----
checkpoint_cv <- readRDS(file.path(DATA_DIR, "checkpoint_cv_5yr.rds"))
minw_used     <- readRDS(file.path(DATA_DIR, "minw_used_5yr.rds"))
radf_results  <- readRDS(file.path(DATA_DIR, "radf_results_5yr.rds"))
series_list   <- readRDS(file.path(DATA_DIR, "series_list_5yr.rds"))
tickers       <- names(series_list)

# ---- 2. Helper: stepwise (real-time) critical value series ----
build_stepwise_cv <- function(dates_for_bsadf, cv_df) {
  cv_df <- cv_df[order(cv_df$checkpoint_date), ]
  out <- data.frame(date = dates_for_bsadf, cv_90 = NA_real_, cv_95 = NA_real_, cv_99 = NA_real_)
  for (i in seq_along(dates_for_bsadf)) {
    d <- dates_for_bsadf[i]
    valid <- cv_df[cv_df$checkpoint_date <= d, ]
    if (nrow(valid) > 0) {
      lv <- valid[nrow(valid), ]
      out$cv_90[i] <- lv$cv_90; out$cv_95[i] <- lv$cv_95; out$cv_99[i] <- lv$cv_99
    }
    # else stays NA — no checkpoint has occurred yet, no real-time judgment possible
  }
  out
}

# ---- 3. Helper: find contiguous exceedance episodes >= min_duration ----
find_episodes <- function(dates, bsadf_vec, cv_vec, min_duration) {
  exceed <- !is.na(cv_vec) & (bsadf_vec > cv_vec)
  if (!any(exceed, na.rm = TRUE)) return(data.frame())
  rl <- rle(exceed)
  ends <- cumsum(rl$lengths); starts <- ends - rl$lengths + 1
  keep <- which(rl$values == TRUE & rl$lengths >= min_duration)
  if (length(keep) == 0) return(data.frame())
  res <- lapply(keep, function(k) {
    s <- starts[k]; e <- ends[k]
    peak_offset <- which.max(bsadf_vec[s:e])
    data.frame(start_date = dates[s], peak_date = dates[s + peak_offset - 1],
               end_date = dates[e], duration = e - s + 1)
  })
  do.call(rbind, res)
}

# ---- 3b. Helper: two independent 0/1 flags for Power BI (separate colors) ----
# flag_90 = 1 when exceeding 90% cv but NOT 95% cv (light shading)
# flag_95 = 1 when exceeding 95% cv (dark shading)
classify_flags <- function(bsadf_vec, cv_90, cv_95) {
  flag_90 <- ifelse(!is.na(cv_90) & bsadf_vec > cv_90 & !(!is.na(cv_95) & bsadf_vec > cv_95), 1L, 0L)
  flag_95 <- ifelse(!is.na(cv_95) & bsadf_vec > cv_95, 1L, 0L)
  list(flag_90 = flag_90, flag_95 = flag_95)
}

# ---- 4. Run episode detection for every ticker, at 90% and 95% ----
all_episodes <- list()
summary_rows <- list()
daily_rows   <- list()

for (tk in tickers) {
  df     <- series_list[[tk]]
  minw   <- minw_used[[tk]]
  n_full <- nrow(df)
  bsadf_vec <- radf_results[[tk]]$bsadf[, 1]
  dates_for_bsadf <- df$date[(minw + 1):n_full]
  stopifnot(length(dates_for_bsadf) == length(bsadf_vec))
  
  stepwise <- build_stepwise_cv(dates_for_bsadf, checkpoint_cv[[tk]])
  
  # PSY (2015b) log(T) minimum-duration rule, per ticker's own n
  min_dur <- round(log(n_full))
  
  ep90 <- find_episodes(dates_for_bsadf, bsadf_vec, stepwise$cv_90, min_dur)
  ep95 <- find_episodes(dates_for_bsadf, bsadf_vec, stepwise$cv_95, min_dur)
  
  if (nrow(ep90) > 0) { ep90$ticker <- tk; ep90$sig_level <- "90%"; ep90$min_duration_used <- min_dur; all_episodes[[paste0(tk, "_90")]] <- ep90 }
  if (nrow(ep95) > 0) { ep95$ticker <- tk; ep95$sig_level <- "95%"; ep95$min_duration_used <- min_dur; all_episodes[[paste0(tk, "_95")]] <- ep95 }
  
  cat(sprintf("%-6s n=%4d min_duration=%d(log(T))  episodes@90%%=%d  episodes@95%%=%d\n",
              tk, n_full, min_dur, nrow(ep90), nrow(ep95)))
  
  summary_rows[[tk]] <- data.frame(
    ticker            = tk,
    n_obs             = n_full,
    minw              = minw,
    min_duration_used = min_dur,
    peak_bsadf        = max(bsadf_vec),
    n_episodes_90     = nrow(ep90),
    n_episodes_95     = nrow(ep95)
  )
  
  flags <- classify_flags(bsadf_vec, stepwise$cv_90, stepwise$cv_95)
  
  daily_rows[[tk]] <- data.frame(
    ticker     = tk,
    date       = dates_for_bsadf,
    bsadf_stat = bsadf_vec,
    cv_90      = stepwise$cv_90,
    cv_95      = stepwise$cv_95,
    cv_99      = stepwise$cv_99,
    flag_90    = flags$flag_90,
    flag_95    = flags$flag_95
  )
}

bubble_periods <- do.call(rbind, all_episodes)
rownames(bubble_periods) <- NULL
bubble_periods <- bubble_periods[, c("ticker", "sig_level", "start_date", "peak_date", "end_date", "duration", "min_duration_used")]

gsadf_summary <- do.call(rbind, summary_rows)
rownames(gsadf_summary) <- NULL

daily_export <- do.call(rbind, daily_rows)
rownames(daily_export) <- NULL

cat("\n=== bubble_periods ===\n")
print(bubble_periods)

cat("\n=== gsadf_summary ===\n")
print(gsadf_summary)

cat("\n=== daily_export flag_90 / flag_95 distribution ===\n")
print(aggregate(cbind(flag_90, flag_95) ~ ticker, data = daily_export, sum))

# ---- 5. Save locally (results folder) + write to PostgreSQL ----
write.csv(bubble_periods, file.path(DATA_DIR_RESULTS, "bubble_periods.csv"), row.names = FALSE)
write.csv(gsadf_summary,  file.path(DATA_DIR_RESULTS, "gsadf_summary.csv"),  row.names = FALSE)

con <- dbConnect(
  RPostgres::Postgres(),
  dbname = "msc_dissertation",
  host   = Sys.getenv("MSC_DISSERTATION_DB_HOST", "localhost"),
  port   = 5432,
  user   = Sys.getenv("MSC_DISSERTATION_DB_USER", "postgres"),
  password = Sys.getenv("MSC_DISSERTATION_DB_PASSWORD")
)

dbWriteTable(con, Id(schema = "bubble_detection", table = "bubble_periods"),
             bubble_periods, overwrite = TRUE, row.names = FALSE)
dbWriteTable(con, Id(schema = "bubble_detection", table = "gsadf_summary"),
             gsadf_summary, overwrite = TRUE, row.names = FALSE)
dbWriteTable(con, Id(schema = "bubble_detection", table = "bsadf_daily_series"),
             daily_export, overwrite = TRUE, row.names = FALSE)

cat("\nWritten to bubble_detection.bubble_periods, gsadf_summary, and bsadf_daily_series (flag_90/flag_95)\n")

dbDisconnect(con)
cat("\n\n========== Segment 2 complete. ==========\n")