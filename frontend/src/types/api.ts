/**
 * Canonical TypeScript Domain & API Contracts mirroring FastAPI Backend Models.
 * Synchronized 1:1 with InvestAI Core Specifications.
 */

// Domain Enums & Literals
export type UserRole = "VIEWER" | "TRADER" | "ADMIN";

export type InvestorProfile = "CONSERVATIVE" | "MODERATE" | "AGGRESSIVE";

export type OrderStatus =
  | "PENDING"
  | "CREATED"
  | "VALIDATED"
  | "ROUTED"
  | "EXECUTED"
  | "FILLED"
  | "CANCELLED"
  | "FAILED"
  | "REJECTED";

export type OrderSide = "BUY" | "SELL";

export type MarketCloseJobStatus =
  | "SCHEDULED"
  | "RUNNING"
  | "COMPLETED"
  | "PARTIALLY_COMPLETED"
  | "SKIPPED_HOLIDAY"
  | "SKIPPED_ALREADY_RUNNING"
  | "FAILED";

export type MarketCloseTriggerType =
  | "AUTOMATIC_SCHEDULE"
  | "MANUAL_OVERRIDE"
  | "BACKTEST_SIMULATION";

// Canonical Entity Contracts
export interface HealthResponse {
  status: string;
  database: string;
  latency_ms: number;
  timestamp: string;
  environment: string;
}

export interface User {
  id: string;
  email: string;
  full_name: string;
  role: UserRole;
  is_active: boolean;
  created_at: string;
  updated_at: string;
  investor_profile?: InvestorProfile;
}

export interface Asset {
  ticker: string;
  name: string;
  asset_type: string;
  currency: string;
  sector: string;
  market: string;
  price_unit?: 1 | 100;
  // Accounting field: the API serializes it as a decimal string (L-01, ADR-0008).
  cedear_ratio?: number | string | null;
}

export interface Holding {
  id: number;
  portfolio_id: string;
  asset_ticker: string;
  quantity: number | string;
  average_buy_price: number | string;
  current_price: number | string;
  price_unit?: 1 | 100;
  price_freshness?: DataFreshness;
  price_is_real?: boolean;
  version?: number;
  market_value_native?: number | string;
  total_cost_native?: number | string;
  unrealized_pnl_native?: number | string;
  total_cost?: number | string | null;
  market_value?: number | string | null;
  unrealized_pnl?: number | string | null;
  unrealized_pnl_pct?: number | string;
  market_value_usd?: number | string | null;
  weight_pct?: number | string | null;
  scale_warning?: string | null;
  asset?: Asset | null;
}

export interface HoldingWithMetrics {
  id: number;
  portfolio_id: string;
  asset_ticker: string;
  quantity: number;
  average_buy_price: number;
  current_price: number;
  price_unit: 1 | 100;
  price_freshness?: DataFreshness;
  price_is_real?: boolean;
  scale_warning?: string | null;
  market_value: number;
  cost_basis: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
  weight_pct: number | null;
  currency: "ARS" | "USD";
  asset?: Asset | null;
}

export interface Portfolio {
  id: string;
  user_id: string;
  name: string;
  investor_profile: InvestorProfile | string;
  cash_balance_ars: number | string;
  cash_balance_usd: number | string;
  total_market_value_ars?: number | string | null;
  total_market_value_usd?: number | string | null;
  total_cost_ars?: number | string | null;
  unrealized_pnl_ars?: number | string | null;
  unrealized_pnl_pct?: number | string | null;
  subtotal_ars?: number | string;
  subtotal_usd?: number | string;
  fx_ccl_used?: number | string | null;
  fx_data_freshness?: DataFreshness;
  stale_tickers?: string[];
  warnings?: string[];
  valuation_status?: "OK" | "PARTIAL_STALE" | "FX_UNAVAILABLE";
  holdings_count?: number;
  holdings?: Holding[];
  version?: number;
  created_at?: string;
  updated_at?: string;
}

export interface CashMovementInput {
  currency: "ARS" | "USD";
  direction: "DEPOSIT" | "WITHDRAW";
  /** Decimal string, greater than zero. */
  amount: string;
}

export interface PortfolioCreateInput {
  name: string;
  investor_profile?: InvestorProfile | string;
  cash_balance_ars?: number | string;
  cash_balance_usd?: number | string;
  holdings?: Array<{
    ticker: string;
    quantity: number;
    average_buy_price?: number;
    current_price?: number;
    currency?: string;
    market?: string;
    asset_type?: string;
    sector?: string;
  }>;
}

export interface RebalanceOrder {
  id?: string;
  portfolio_id: string;
  ticker: string;
  side: OrderSide | string;
  currency?: "ARS" | "USD";
  price_unit?: 1 | 100;
  is_executable?: boolean;
  price_freshness?: DataFreshness;
  current_weight: string | number;
  target_weight: string | number;
  delta_weight?: string | number;
  delta_amount: string | number;
  estimated_shares: string | number;
  price_used: string | number;
  status: OrderStatus | string;
  justification?: string;
  created_at?: string;
}

export interface ToleranceBandItem {
  ticker: string;
  current_weight: number;
  target_weight: number;
  lower_band: number;
  upper_band: number;
  is_breached: boolean;
  breach_direction: "UPPER" | "LOWER" | "NONE";
  delta_weight: number;
}

export type RebalanceQuantStrategy =
  | "AUTO"
  | "CONSERVATIVE"
  | "MODERATE"
  | "AGGRESSIVE"
  | "EQUAL_WEIGHT";

export interface AssetFundamentalQuantMetrics {
  ticker: string;
  name: string;
  asset_type: "STOCK" | "CEDEAR" | "BOND" | string;
  currency: "ARS" | "USD" | string;
  sector: string;
  reference_price: number;
  history_start_date: string;
  history_years_available: number;
  data_points_count: number;
  cagr_annualized: number;
  volatility_annualized: number;
  sharpe_ratio: number;
  sortino_ratio: number;
  max_drawdown: number;
  beta_market: number;
  var_95_daily: number;
  composite_quant_return: number;
  pe_ratio?: number | null;
  pb_ratio?: number | null;
  roe_pct?: number | null;
  debt_to_equity?: number | null;
  dividend_yield_pct?: number | null;
  market_cap_usd?: number | null;
  ytm_tir_pct?: number | null;
  modified_duration?: number | null;
  parity_pct?: number | null;
  cedear_ratio?: number | null;
  underlying_ticker?: string | null;
  current_weight?: number;
  target_weight?: number;
  data_source?: string;
}

export interface RebalanceSimulationResult {
  portfolio_id: string;
  needs_rebalancing: boolean;
  total_portfolio_value: number;
  base_currency: "ARS" | "USD";
  breached_tickers: string[];
  orders: RebalanceOrder[];
  generated_at: string;
  strategy_used?: string;
  asset_metrics?: AssetFundamentalQuantMetrics[];
  total_buy_amount?: number;
  total_sell_amount?: number;
  net_cash_flow?: number;
  available_cash?: number;
  is_liquidity_sufficient?: boolean;
  liquidity_warning?: string | null;
  is_simulated_data?: boolean;
  returns_source?: string;
  simulation_notice?: string | null;
}

export interface RiskAuditSnapshot {
  id: string;
  portfolio_id: string;
  compliance_status: "COMPLIANCE_OK" | "BREACH_DETECTED" | string;
  total_rules_evaluated?: number;
  critical_alerts_count: number;
  notification_status?: string;
  report_payload: Record<string, unknown> | string;
  created_at: string;
  metrics?: Record<string, unknown>;
}

export interface PortfolioCloseProcessResult {
  portfolio_id: string;
  status: "SUCCESS" | "FAILED" | "SKIPPED";
  total_portfolio_value: string;
  needs_rebalancing: boolean;
  breached_tickers: string[];
  orders_generated_count: number;
  fsm_batch_id: string | null;
  error_message: string | null;
  snapshot_id?: string | null;
}

export interface MarketCloseJobReport {
  job_id: string;
  target_date: string;
  trigger_type: MarketCloseTriggerType;
  status: MarketCloseJobStatus;
  portfolios_evaluated: number;
  portfolios_succeeded: number;
  portfolios_failed: number;
  portfolios_skipped: number;
  orders_generated_total: number;
  duration_seconds: number;
  dry_run: boolean;
  base_currency: "ARS" | "USD";
  portfolio_results: PortfolioCloseProcessResult[];
}

// API Envelopes
export interface ResponseMeta {
  request_id: string;
  timestamp?: string;
}

export interface APIResponse<T> {
  success: boolean;
  data: T;
  meta: ResponseMeta;
}

export interface AuthTokenResponse {
  access_token: string;
  refresh_token: string;
  token_type: string;
  expires_in?: number;
}

export interface LoginCredentials {
  email: string;
  password: string;
}

export interface RegisterData {
  email: string;
  password: string;
  full_name: string;
  investor_profile?: InvestorProfile;
}

// Broker Statement Ingestion Contracts
export interface BrokerReportUploadResponse {
  job_id?: string;
  filename: string;
  detected_broker?: string;
  total_rows_parsed: number;
  valid_records_count: number;
  rejected_records_count: number;
  message: string;
  portfolio_id?: string;
  created_at?: string;
  reconciliation?: {
    mode?: string;
    holdings_added?: number;
    holdings_updated?: number;
    holdings_removed?: number;
    warnings?: string[];
  };
  warnings?: string[];
}

// Market Data & Real-Time BYMA Contracts
export type DataFreshness = "LIVE" | "DELAYED" | "STALE";

export type MarketCalendarId =
  | "BYMA_EQUITY"
  | "BYMA_FIXED_INCOME"
  | "US_EQUITIES_23X5"
  | "CRYPTO_24X7";

export type SessionState =
  | "CORE"
  | "PRE_MARKET"
  | "POST_MARKET"
  | "OVERNIGHT"
  | "MAINTENANCE"
  | "CLOSED"
  | "CONTINUOUS_24X7";

export interface MarketSessionSummary {
  state: SessionState;
  is_trading_active: boolean;
}

export type CedearGapReason =
  | "BYMA_MARKET_OPEN"
  | "UNCONFIRMED_RATIO"
  | "NO_REAL_BYMA_CLOSE"
  | "STALE_BYMA_CLOSE"
  | "NO_REAL_CCL"
  | "STALE_CCL"
  | "NO_US_PRICE"
  | "US_PRICE_NOT_AFTER_BYMA_CLOSE"
  | "STALE_US_PRICE"
  | "RATIO_SUSPECT";

export interface CedearOvernightGap {
  ticker?: string;
  underlying_ticker?: string | null;
  ratio: number | null;
  theoretical_price_ars: number | null;
  gap_nominal_ars: number | null;
  gap_pct: number | null;
  byma_close_ars: number | null;
  byma_close_at: string | null;
  us_price_usd: number | null;
  us_price_at: string | null;
  us_price_session: SessionState | null;
  us_current_session: SessionState;
  ccl_rate: number | null;
  ccl_observed_at: string | null;
  ccl_source?: string | null;
  overnight_source_available: boolean;
  gap_reason: CedearGapReason | (string & {}) | null;
  informational_only?: boolean;
  theoretical_currency?: string;
  us_currency?: string;
}

export interface MarketDataFreshness {
  data_freshness: DataFreshness;
  last_real_update_at: string | null;
  stale_after_seconds: number;
  delayed_after_seconds: number;
  age_seconds: number | null;
  fx_data_freshness: DataFreshness;
  fx_last_real_update_at: string | null;
}

export interface MarketQuote {
  ticker: string;
  name: string;
  asset_type: "STOCK" | "CEDEAR" | "BOND" | "OTHER";
  currency: "ARS" | "USD";
  price_unit?: 1 | 100;
  market_calendar?: MarketCalendarId;
  session_state?: SessionState;
  market_open?: boolean;
  price_in_session?: boolean;
  last_price: number;
  open_price?: number;
  high_price?: number;
  low_price?: number;
  previous_close?: number;
  change_pct: number;
  change_nominal: number;
  volume_shares?: number;
  volume_amount?: number;
  updated_at: string;
  data_source?: string;
  data_freshness?: DataFreshness;
  last_real_update_at?: string | null;
  overnight_gap?: CedearOvernightGap | null;
}

export interface MarketStatusInfo {
  is_open: boolean;
  market_name: string;
  timezone: string;
  current_time: string;
  next_change: string;
  message: string;
}

export interface HistoricalBar {
  timestamp: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

// Order Execution Contracts
export interface CreateOrderPayload {
  portfolio_id: string;
  ticker: string;
  side: "BUY" | "SELL";
  order_type: "MARKET" | "LIMIT";
  /** Whole units only: the server rejects fractional quantities. */
  quantity: number;
  /** Optional/null in MARKET (server resolves price); required > 0 in LIMIT. */
  price: number | null;
  currency?: "ARS" | "USD";
  justification?: string;
  idempotency_key?: string;
}

export interface OrderRecord {
  id: string;
  portfolio_id: string;
  ticker: string;
  side: "BUY" | "SELL";
  order_type: "MARKET" | "LIMIT";
  currency: "ARS" | "USD";
  limit_price?: number | null;
  quantity: number;
  price: number;
  gross_amount: number;
  total_fees: number;
  net_amount: number;
  status: OrderStatus;
  justification?: string;
  created_at: string;
}
