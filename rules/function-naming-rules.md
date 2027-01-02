# Function Naming Rules

Name every function, method, nested helper, and callback so a reader understands **what it acts on and what it does** at the call site without opening its body.

## Rules

1. **Include the domain subject, not just a generic verb or noun.**
   - Avoid bare or ambiguous names like `get_data`, `handle`, `build_error`, `filter_items`, or `snapshot`.
   - Name the concrete subject and action: `fetch_user_profile`, `handle_webhook_event`, `build_http_timeout_error`, `filter_expired_sessions`, `snapshot_cart_items`.
2. **Describe behavior rather than the caller.**
   - Avoid caller-coupled names like `load_config_for_export` or `gather_dashboard_data` that tie a function to one entry point while hiding what it actually loads, computes, or handles.
   - Name the behavior and its fallback or output: `load_settings_or_defaults`, `collect_monthly_billing_totals`, `fetch_inventory_or_mark_unavailable`.
3. **Spell out non-obvious domain nouns instead of compressing to short abbreviations.**
   - Avoid opaque or ambiguous abbreviations like `inv_lines`, `acct_bal`, or `tx_kept` when the full domain terms are clearer (`invoice_line_items`, `account_balance`, `retained_transactions`).
   - Keep unambiguous conventions already established in the language, ecosystem, or module (such as `http`, `url`, `id`, `json`, or thin wrappers that mirror an external tool's or API's own command names).
4. **Apply the same standard to nested helpers and callbacks.**
   - Inner functions, closures, and callbacks passed to wrappers, retries, or fallbacks (`run`, `wrapped`, `on_error`, `record`) still need names that state their intent (`fetch_active_subscriptions`, `record_cache_miss_warning`, `log_webhook_delivery_failure`).
5. **Prefer natural domain concepts over mechanical concatenation — and comment subtle distinctions.**
   - Do not bloat a name by listing every internal input or data structure when a concise domain phrase captures the intent (for example, prefer `find_active_and_trial_accounts` over `find_paid_subscription_row_and_free_trial_flag_accounts`).
   - When a concise domain term carries a non-obvious distinction (such as `settled` vs. `pending`, or `soft-deleted` vs. `archived`), add a concise one- or two-line comment right above the function defining the terms.
