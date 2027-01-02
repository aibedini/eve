"""Tiered validation: run only the tests a change can actually affect.

The full suite takes ~15 minutes and most of it has nothing to do with the file you just
edited. This script maps changed files to the modules that can fail because of them, and
runs them in three tiers so ordinary development never pays for the whole suite:

  Tier 1 (default, target <= 30 s)  unit tests for the changed modules, syntax/import of
                                    the changed files, targeted regression. No real
                                    sleeps, no real Redis, no benchmarks.
  Tier 2 (pre-commit, target <= 2m) Tier 1 plus the integration suites the change can
                                    touch (renew consistency, scheduler, snapshot/fake
                                    Redis, SSE, UI audit).
  Tier 3 (release / CI / nightly)   the full suite, the real-Redis multi-process harness
                                    and the capacity/scale benchmarks. NEVER run this in
                                    an ordinary iteration.

Fail-fast: modules run sequentially in high-signal order and the first failure stops the
run, so a broken change is debugged at the cheapest tier that catches it.

Usage:
    .venv\\Scripts\\python.exe scripts\\affected_tests.py                  # Tier 1, git diff
    .venv\\Scripts\\python.exe scripts\\affected_tests.py --tier 2
    .venv\\Scripts\\python.exe scripts\\affected_tests.py --changed panel/jobs/schedulers.py
    .venv\\Scripts\\python.exe scripts\\affected_tests.py --list
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

#: path prefix -> (tier-1 modules, tier-2 extra modules). Longest prefix wins, so a more
#: specific mapping can refine a broad one.
MAPPING = (
    ('panel/live_stream.py', (
        ['tests.test_live_stream_relay'], ['tests.test_sse_updates'],
    )),
    ('telegram_bot_worker.py', (
        ['tests.test_telegram_workspace', 'tests.test_telegram_rotate'],
        ['tests.test_telegram_reseller_scoping', 'tests.test_telegram_reseller_bots'],
    )),
    ('panel/services/telegram_workspace.py', (
        ['tests.test_telegram_workspace'], ['tests.test_support_workspace'],
    )),
    ('panel/services/telegram_recovery.py', (
        ['tests.test_telegram_workspace'], ['tests.test_xui_server_operations'],
    )),
    ('panel/services/xui_recovery.py', (
        ['tests.test_xui_server_operations'], ['tests.test_worker_inventory'],
    )),
    ('panel/services/xui_traffic_view.py', (
        ['tests.test_xui_server_operations'], ['tests.test_server_network'],
    )),
    ('panel/services/royalty_followup.py', (
        ['tests.test_royalty_followup'], ['tests.test_sms_lifecycle_invalidation'],
    )),
    ('panel/routes/royalty.py', (
        ['tests.test_royalty_followup'], ['tests.test_i18n_pages', 'tests.test_ui_design_system'],
    )),
    ('panel/routes/support.py', (
        ['tests.test_support_workspace'], ['tests.test_ui_design_system', 'tests.test_telegram_rotate'],
    )),
    ('panel/services/support.py', (
        ['tests.test_support_workspace'], ['tests.test_sms_gateway_events'],
    )),
    ('panel/models/support.py', (
        ['tests.test_support_workspace'], [],
    )),
    ('alembic/versions/8ae6d12c4b97_', (
        ['tests.test_support_workspace'], [],
    )),
    ('alembic/versions/6c2b98d107ef_', (
        ['tests.test_alembic_pricing_catalogs'], [],
    )),
    ('alembic/versions/4fdb05815625_', (
        ['tests.test_alembic_reseller_costs'], [],
    )),
    ('panel/services/server_network.py', (
        ['tests.test_server_network'], [],
    )),
    ('panel/services/xui_live.py', (
        ['tests.test_server_network'], ['tests.test_server_polling', 'tests.test_worker_inventory'],
    )),
    ('panel/services/xui_api_report.py', (
        ['tests.test_xui_api_report'], ['tests.test_certificate_monitor'],
    )),
    ('panel/services/xui_live_details.py', (
        ['tests.test_xui_live_details', 'tests.test_server_network'], ['tests.test_xui_api_report'],
    )),
    ('static/server-live-details.js', (
        ['tests.test_ui_design_system'], ['tests.test_i18n_pages'],
    )),
    ('static/server-details.js', (
        ['tests.test_ui_design_system'], ['tests.test_i18n_pages'],
    )),
    ('static/server-network.js', (
        ['tests.test_server_network'], ['tests.test_ui_design_system'],
    )),
    ('panel/core/refresh_policy.py', (
        # test_refresh_policy is the OLD policy suite and was missing from the first
        # version of this map: a rewrite of the fetcher loop left one of its tests driving
        # a loop that no longer returns, and Tier 1/2 never saw it. It hung the CI
        # integration job for 45 minutes. Keep it here.
        ['tests.test_server_polling', 'tests.test_refresh_policy'],
        ['tests.test_watch_propagation_crossprocess', 'tests.test_client_mutation_result'],
    )),
    ('panel/core/redis_client.py', (
        ['tests.test_per_server_redis', 'tests.test_snapshot_redis'],
        ['tests.test_watch_propagation_crossprocess', 'tests.test_snapshot_delta',
         'tests.test_refresh_lock_scoping'],
    )),
    ('panel/core/panel_limits.py', (
        ['tests.test_panel_limits', 'tests.test_server_polling'],
        ['tests.test_mutation_scale'],
    )),
    ('panel/core/snapshot_delta.py', (
        ['tests.test_snapshot_delta'],
        ['tests.test_sse_updates', 'tests.test_client_events'],
    )),
    ('panel/core/node_mirrors.py', (
        ['tests.test_node_mirrors'],
        ['tests.test_3xui_compat', 'tests.test_telemetry_pipeline_integration'],
    )),
    ('panel/core/account_stats.py', (
        ['tests.test_account_stats'],
        ['tests.test_regression_matrix', 'tests.test_snapshot_model'],
    )),
    ('panel/core/snapshot_model.py', (
        ['tests.test_snapshot_model', 'tests.test_snapshot_redis'],
        ['tests.test_snapshot_delta', 'tests.test_regression_matrix'],
    )),
    ('panel/core/memory_probe.py', (
        ['tests.test_memory_probe'],
        ['tests.test_memory_report', 'tests.test_server_polling'],
    )),
    ('panel/core/alloc_probe.py', (
        # The one-shot allocator diagnostic: protocol, fallbacks and the no-PII contract.
        ['tests.test_alloc_probe'],
        ['tests.test_memory_routes'],
    )),
    ('panel/core/memory_report.py', (
        # Attribution is the module the whole memory pass is read through: an edit here
        # can silently change what Settings -> Overview reports, so its own suite is
        # Tier 1 and never "unmapped" (the map had no entry for it).
        ['tests.test_memory_report'],
        ['tests.test_measure_snapshot_footprint', 'tests.test_memory_routes'],
    )),
    ('panel/jobs/schedulers.py', (
        # test_refresh_lock_scoping inspects this module's source (the fetch path must not
        # take the snapshot lock) and was missing from the first version of this map: a
        # rewrite of background_data_fetcher passed Tier 1/2 and only failed in CI.
        ['tests.test_server_polling', 'tests.test_refresh_lock_scoping',
         'tests.test_telemetry_pipeline_integration'],
        ['tests.test_refresh_reconcile', 'tests.test_sse_updates',
         'tests.test_usage_intelligence_observability', 'tests.test_refresh_policy'],
    )),
    ('panel/jobs/refresh.py', (
        ['tests.test_config_vs_telemetry', 'tests.test_server_polling',
         'tests.test_refresh_mutations'],
        ['tests.test_regression_matrix', 'tests.test_renew_consistency',
         'tests.test_client_mutation_result', 'tests.test_refresh_reconcile'],
    )),
    ('panel/routes/admin.py', (
        ['tests.test_reseller_management', 'tests.test_server_deletion',
         'tests.test_get_servers_v3'],
        ['tests.test_regression_matrix'],
    )),
    ('panel/services/billing.py', (
        ['tests.test_reseller_management', 'tests.test_reseller_statement', 'tests.test_package_visibility'],
        ['tests.test_renew_consistency', 'tests.test_telegram_reseller_scoping', 'tests.test_telegram_reseller_bots'],
    )),
    ('panel/services/client_mutation_queue.py', (
        ['tests.test_client_mutation_queue'], ['tests.test_renew_consistency', 'tests.test_security_hardening'],
    )),
    ('panel/routes/packages.py', (
        ['tests.test_reseller_management', 'tests.test_package_visibility'],
        ['tests.test_renew_consistency'],
    )),
    ('panel/routes/finance.py', (
        ['tests.test_reseller_statement'], [],
    )),
    ('panel/routes/clients.py', (
        ['tests.test_renew_consistency', 'tests.test_renew_expiry_normalization'],
        ['tests.test_renew_enable', 'tests.test_regression_matrix',
         'tests.test_client_rotate', 'tests.test_config_vs_telemetry'],
    )),
    ('panel/routes/content.py', (
        # Content management: FAQs, apps, announcements and the online chat scripts
        # (including their activate/deactivate pair).
        ['tests.test_online_chat_scripts'],
        ['tests.test_i18n_pages', 'tests.test_ui_design_system'],
    )),
    ('panel/routes/backups.py', (
        # Large-backup download: X-Accel-Redirect is only offered when the nginx
        # worker can actually read the file (see _nginx_can_read).
        ['tests.test_backup_download_nginx'],
        ['tests.test_backup_policy', 'tests.test_system_update'],
    )),
    ('panel/routes/subscription_pages.py', (
        # The public subscription page: expiry countdown, statistics line and the
        # "when did it run out" notice. This route had no mapping at all, so editing
        # the page a customer reads ran no test.
        ['tests.test_subscription_expiry_countdown',
         'tests.test_subscription_ended_notice'],
        ['tests.test_subscription_cache', 'tests.test_custom_subscriptions',
         'tests.test_ui_design_system'],
    )),
    ('panel/services/subscription_details.py', (
        ['tests.test_subscription_details'], ['tests.test_subscription_live_content'],
    )),
    ('static/sub-details.js', (
        ['tests.test_subscription_details'], ['tests.test_ui_design_system'],
    )),
    ('panel/services/subscription_ended.py', (
        ['tests.test_subscription_ended_notice'],
        ['tests.test_subscription_cache'],
    )),
    ('panel/core/digits.py', (
        ['tests.test_subscription_expiry_countdown',
         'tests.test_subscription_ended_notice'],
        ['tests.test_ui_design_system'],
    )),
    ('panel/routes/dashboard.py', (
        ['tests.test_sse_updates', 'tests.test_dashboard_rate_limit'],
        ['tests.test_client_events', 'tests.test_server_polling',
         'tests.test_subscription_scope', 'tests.test_refresh_policy'],
    )),
    ('panel/routes/doctor.py', (
        ['tests.test_server_polling'],
        ['tests.test_observability'],
    )),
    ('panel/routes/system.py', (
        # The memory endpoint lives here (and the updater); its contract is asserted by
        # test_memory_routes, which had no mapping to reach it.
        ['tests.test_memory_routes'],
        ['tests.test_system_update', 'tests.test_security_headers'],
    )),
    ('panel/routes/pages.py', (
        # Page routes carry the settings context (including the low-volume threshold
        # the notification pipeline actually uses), so the i18n catalog scan belongs
        # here: a new _() string on this page must exist in its catalog.
        ['tests.test_ui_design_system', 'tests.test_i18n_pages'],
        ['tests.test_subscription_scope', 'tests.test_static_deploy_contract'],
    )),
    ('panel/adapters/xui.py', (
        ['tests.test_3xui_compat', 'tests.test_panel_capabilities',
         'tests.test_renew_membership_enable', 'tests.test_xui_csrf_session',
         'tests.test_inbound_client_gap'],
        ['tests.test_regression_matrix', 'tests.test_renew_enable',
         'tests.test_renew_activation_layers'],
    )),
    ('panel/adapters/xui_traffic_snapshot.py', (
        ['tests.test_3xui_compat'],
        ['tests.test_server_polling', 'tests.test_renew_consistency'],
    )),
    ('panel/services/panel_capabilities.py', (
        # The planner that decides which panel API a mutation may use. Nothing ran
        # when it changed before this entry existed, which is how a capability
        # regression reaches production with a green Tier 1/2.
        ['tests.test_panel_capabilities'],
        ['tests.test_3xui_compat', 'tests.test_renew_consistency',
         'tests.test_renew_enable'],
    )),
    ('panel/services/renew_activation.py', (
        ['tests.test_renew_activation_layers', 'tests.test_renew_expiry_normalization'],
        ['tests.test_renew_consistency', 'tests.test_renew_enable',
         'tests.test_renew_notifications'],
    )),
    ('panel/services/renew_progress.py', (
        ['tests.test_renew_progress'],
        ['tests.test_renew_consistency', 'tests.test_renew_notifications'],
    )),
    ('static/renew-progress.js', (
        ['tests.test_renew_progress', 'tests.test_ui_design_system'],
        ['tests.test_renew_ui_state', 'tests.test_static_deploy_contract'],
    )),
    ('templates/components/renew_progress.html', (
        ['tests.test_renew_progress', 'tests.test_ui_design_system'],
        ['tests.test_renew_ui_state'],
    )),
    ('panel/services/renew_notifications.py', (
        # The once-per-operation customer confirmation. Its whole point is that it is
        # sent by a path that is NOT the request, so both the sender and the reconciler
        # that calls it are in Tier 1.
        ['tests.test_renew_notifications'],
        ['tests.test_renew_consistency', 'tests.test_renew_activation_job'],
    )),
    ('panel/services/renew_finalization.py', (
        # The business finalizer: exactly-once transaction/renewal-event recording for
        # a renewal whose activation has not converged.
        ['tests.test_renew_consistency', 'tests.test_renew_notifications'],
        ['tests.test_renew_activation_job', 'tests.test_renew_enable',
         'tests.test_usage_intelligence_events'],
    )),
    ('panel/services/client_operations.py', (
        ['tests.test_renew_consistency', 'tests.test_client_operation_guard'],
        ['tests.test_renew_activation_job', 'tests.test_renew_enable',
         'tests.test_client_rotate'],
    )),
    ('panel/jobs/renew_activation.py', (
        # Activation-only reconciliation after the request has answered.
        ['tests.test_renew_activation_job', 'tests.test_renew_notifications'],
        ['tests.test_renew_consistency', 'tests.test_renew_enable'],
    )),
    ('panel/services/client_state.py', (
        ['tests.test_client_mutation_result'],
        ['tests.test_regression_matrix', 'tests.test_renew_consistency'],
    )),
    ('panel/jobs/messaging.py', (
        # The depletion delivery gates live here. The map had no entry for this module,
        # so changing what may suppress a terminal SMS ran no notification test at all:
        # the cross-state cooldown shipped because nothing exercised the gate.
        ['tests.test_sms_terminal_transitions', 'tests.test_telemetry_state_transitions'],
        ['tests.test_telemetry_pipeline_integration', 'tests.test_sms_lifecycle_invalidation',
         'tests.test_sms_meta_generation'],
    )),
    ('panel/services/telemetry_state.py', (
        ['tests.test_sms_terminal_transitions', 'tests.test_telemetry_state_transitions'],
        ['tests.test_telemetry_pipeline_integration'],
    )),
    ('panel/services/depletion_pipeline.py', (
        ['tests.test_telemetry_state_transitions'],
        ['tests.test_telemetry_pipeline_integration', 'tests.test_sms_terminal_transitions'],
    )),
    ('panel/routes/messaging.py', (
        # The SMS audience preview API behind the SMS Center overview and audience tab.
        ['tests.test_sms_gateway_events'],
        ['tests.test_sms_candidate_decisions', 'tests.test_sms_candidate_evaluator',
         'tests.test_sms_center_copy'],
    )),
    ('panel/core/i18n.py', (
        # Panel-language lookup (English text is the key) and its per-page catalogs.
        ['tests.test_i18n_pages'],
        ['tests.test_sms_center_copy', 'tests.test_ui_design_system'],
    )),
    ('panel/i18n/', (
        ['tests.test_i18n_pages'],
        ['tests.test_sms_center_copy', 'tests.test_ui_design_system'],
    )),
    ('scripts/i18n_scan.py', (
        ['tests.test_i18n_pages'],
        ['tests.test_ui_design_system'],
    )),
    ('templates/finance.html', (
        ['tests.test_i18n_pages'],
        ['tests.test_ui_design_system', 'tests.test_renew_ui_state'],
    )),
    ('templates/servers.html', (
        ['tests.test_i18n_pages'],
        ['tests.test_ui_design_system', 'tests.test_renew_ui_state'],
    )),
    ('templates/server_details.html', (
        ['tests.test_i18n_pages', 'tests.test_server_network'], ['tests.test_ui_design_system'],
    )),
    ('templates/admins.html', (
        ['tests.test_i18n_pages'],
        ['tests.test_ui_design_system', 'tests.test_renew_ui_state'],
    )),
    ('templates/settings.html', (
        ['tests.test_i18n_pages'],
        ['tests.test_ui_design_system', 'tests.test_renew_ui_state'],
    )),
    ('templates/subscription.html', (
        # The customer-facing page: countdown script, statistics line and the
        # "ended at" sentence all live here.
        ['tests.test_subscription_expiry_countdown',
         'tests.test_subscription_ended_notice', 'tests.test_ui_design_system',
         'tests.test_subscription_page_layout'],
        ['tests.test_subscription_scope', 'tests.test_static_deploy_contract',
         'tests.test_subscription_visual_harness'],
    )),
    ('panel/services/subscription_layout.py', (
        ['tests.test_subscription_page_layout'],
        ['tests.test_i18n_pages'],
    )),
    ('panel/services/manual_setup.py', (
        ['tests.test_manual_setup'],
        ['tests.test_subscription_page_layout'],
    )),
    ('static/sub-manual-setup.js', (
        ['tests.test_manual_setup'],
        ['tests.test_ui_design_system', 'tests.test_i18n_pages'],
    )),
    ('static/server-access-selector.js', (
        # The selector shared by the Users and Subscription Manager pages; its
        # behaviour is covered by tests/server-access-selector.test.js (node --test).
        ['tests.test_i18n_pages'],
        ['tests.test_ui_design_system', 'tests.test_static_caching'],
    )),
    ('static/sub-layout-editor.js', (
        ['tests.test_i18n_pages', 'tests.test_subscription_page_layout'],
        [],
    )),
    ('static/subscription-templates.css', (
        ['tests.test_subscription_page_layout'],
        ['tests.test_static_deploy_contract'],
    )),
    ('templates/sub_manager.html', (
        ['tests.test_i18n_pages', 'tests.test_online_chat_scripts',
         'tests.test_subscription_page_layout'],
        ['tests.test_ui_design_system', 'tests.test_renew_ui_state'],
    )),
    ('templates/monitor.html', (
        ['tests.test_i18n_pages'],
        ['tests.test_ui_design_system', 'tests.test_renew_ui_state'],
    )),
    ('templates/base.html', (
        # The shell every page extends: sidebar, topbar and the _t() helper.
        ['tests.test_i18n_pages', 'tests.test_sms_center_copy'],
        ['tests.test_ui_design_system', 'tests.test_renew_ui_state',
         'tests.test_static_deploy_contract'],
    )),
    ('panel/routes/sms_gateway_events.py', (
        # Signed GMweb SMS evidence ingestion and the delivery pipeline projection.
        ['tests.test_sms_gateway_events'],
        ['tests.test_alembic_sms_gateway_events', 'tests.test_alembic_gmweb_contract_v5'],
    )),
    ('panel/core/sms_center_copy.py', (
        # Every visible SMS Center string, in both panel languages.
        ['tests.test_sms_center_copy'],
        ['tests.test_sms_gateway_events', 'tests.test_ui_design_system'],
    )),
    ('templates/sms_center.html', (
        ['tests.test_sms_center_copy'],
        ['tests.test_sms_gateway_events', 'tests.test_ui_design_system'],
    )),
    ('static/sms-center.js', (
        ['tests.test_sms_center_copy'],
        ['tests.test_sms_gateway_events', 'tests.test_ui_design_system'],
    )),
    ('static/dashboard_live.js', (
        # Node regressions for the dashboard sync coordinator and boot cache.
        ['tests.test_dashboard_live', 'tests.test_dashboard_rate_limit'],
        ['tests.test_ui_design_system', 'tests.test_static_caching'],
    )),
    ('static/dashboard_boot_cache.js', (
        ['tests.test_dashboard_live'],
        ['tests.test_ui_design_system', 'tests.test_static_caching'],
    )),
    ('static/dashboard.js', (
        # The dashboard's renewal modal and recovery contract used to be inline in
        # templates/dashboard.html, so moving the JS silently stopped this bundle from
        # being tested when it changed. Longest prefix wins over the generic static/.
        ['tests.test_dashboard_live', 'tests.test_renew_ui_state', 'tests.test_renewal_evidence',
         'tests.test_p0_renewal_recovery_contract', 'tests.test_dashboard_rate_limit'],
        ['tests.test_ui_design_system', 'tests.test_dashboard_live',
         'tests.test_static_caching'],
    )),
    ('templates/dashboard.html', (
        ['tests.test_dashboard_live', 'tests.test_i18n_pages',
         'tests.test_renew_ui_state'],
        ['tests.test_ui_design_system', 'tests.test_subscription_scope',
         'tests.test_static_deploy_contract'],
    )),
    ('templates/', (
        ['tests.test_ui_design_system', 'tests.test_renew_ui_state'],
        ['tests.test_subscription_scope', 'tests.test_static_deploy_contract',
         'tests.test_subscription_visual_harness'],
    )),
    ('static/', (
        ['tests.test_ui_design_system'],
        ['tests.test_static_caching', 'tests.test_static_deploy_contract'],
    )),
    ('docs/', (
        ['tests.test_docs_index'],
        ['tests.test_ci_guards'],
    )),
    ('panel/services/reachability.py', (
        ['tests.test_server_reachability'],
        ['tests.test_subscription_inbound_status', 'tests.test_get_servers_v3',
         'tests.test_server_deletion'],
    )),
    ('panel/adapters/reachability_probes.py', (
        ['tests.test_server_reachability'], [],
    )),
    ('panel/jobs/reachability.py', (
        ['tests.test_server_reachability'], ['tests.test_worker_inventory'],
    )),
    ('alembic/versions/a7d3e9c41f20_', (
        ['tests.test_server_reachability'], [],
    )),
    ('static/sub-inbound-status.js', (
        ['tests.test_server_reachability', 'tests.test_subscription_inbound_status'],
        ['tests.test_ui_design_system'],
    )),
    ('scripts/measure_snapshot_footprint.py', (
        # Longest prefix wins, so the measurement script gets its own counters test
        # instead of falling through to the generic scripts/ entry.
        ['tests.test_measure_snapshot_footprint'],
        ['tests.test_memory_report'],
    )),
    ('scripts/memory_attribution.py', (
        ['tests.test_memory_attribution'],
        ['tests.test_memory_report'],
    )),
    ('scripts/forensic_renew_activation.py', (
        # The operator's tool for "renewed but still inactive"; its classifications are
        # the contract, so its own suite is the Tier 1 for an edit here.
        ['tests.test_forensic_renew_activation'],
        ['tests.test_panel_capabilities', 'tests.test_renew_activation_layers'],
    )),
    ('scripts/', (
        ['tests.test_ci_guards'],
        ['tests.test_benchmark_harness'],
    )),
    ('setup.sh', (
        # The installer owns the nginx template (incl. /protected-backups/) and the
        # permissions the nginx worker needs to serve large backups.
        ['tests.test_system_update', 'tests.test_eve_cli_health'],
        ['tests.test_backup_download_nginx'],
    )),
    ('app.py', (
        ['tests.test_server_polling'],
        ['tests.test_regression_matrix', 'tests.test_security_headers'],
    )),
)

#: Always part of Tier 2: they are the cross-cutting guards that a change in any of the
#: paths above can break.
TIER2_ALWAYS = (
    'tests.test_ui_design_system',
    'tests.test_ci_guards',
)

TIER3 = (
    ('full unittest suite', [sys.executable, '-m', 'unittest', 'discover', '-s', 'tests']),
    ('real-Redis multi-process harness',
     [sys.executable, 'scripts/integration_redis_multiprocess.py']),
    ('HOT capacity (virtual time)', [sys.executable, 'scripts/benchmark_hot_capacity.py']),
    ('scheduling wall-clock benchmark (quick)',
     [sys.executable, 'scripts/benchmark_per_server_scheduling.py', '--quick']),
)


def changed_files(explicit=None):
    if explicit:
        return [path.replace('\\', '/') for path in explicit]
    try:
        out = subprocess.run(['git', 'diff', '--name-only', 'HEAD'],
                             cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
        names = [line.strip() for line in out.stdout.splitlines() if line.strip()]
        out2 = subprocess.run(['git', 'ls-files', '--others', '--exclude-standard'],
                              cwd=REPO_ROOT, capture_output=True, text=True, timeout=30)
        names += [line.strip() for line in out2.stdout.splitlines() if line.strip()]
        return [name.replace('\\', '/') for name in names]
    except Exception:
        return []


def modules_for(files, tier):
    tier1, tier2 = [], []
    for path in files:
        best = None
        for prefix, (t1, t2) in MAPPING:
            if path.startswith(prefix) and (best is None or len(prefix) > len(best[0])):
                best = (prefix, t1, t2)
        if best is None:
            continue
        for module in best[1]:
            if module not in tier1:
                tier1.append(module)
        for module in best[2]:
            if module not in tier2:
                tier2.append(module)
    if tier == 1:
        return tier1
    ordered = list(tier1)
    for module in list(tier2) + list(TIER2_ALWAYS):
        if module not in ordered:
            ordered.append(module)
    return ordered


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--tier', type=int, default=1, choices=(1, 2, 3))
    parser.add_argument('--changed', nargs='*', default=None,
                        help='files to map (default: git diff + untracked)')
    parser.add_argument('--list', action='store_true', help='print the plan and exit')
    parser.add_argument('--budget-seconds', type=float, default=None,
                        help='stop before starting a module that would exceed it')
    parser.add_argument('--verbose', action='store_true')
    args = parser.parse_args()

    files = changed_files(args.changed)
    budget = args.budget_seconds
    if budget is None:
        budget = {1: 30.0, 2: 120.0, 3: 0.0}[args.tier]
    print('changed files (%d): %s' % (len(files), ', '.join(files) or '(none)'))

    if args.tier == 3:
        print('TIER 3 invokes the full suite and the real-backend harnesses:')
        for label, command in TIER3:
            print('  - %s: %s' % (label, ' '.join(command)))
        if args.list:
            return 0
        print('refusing to run Tier 3 from this script; run the commands above explicitly '
              '(release/CI only)')
        return 0

    modules = modules_for(files, args.tier)
    if not modules:
        print('no mapped test modules for these files; nothing to run at Tier %d' % args.tier)
        return 0
    print('Tier %d plan (%d modules, budget %ss):' % (args.tier, len(modules), budget))
    for module in modules:
        print('  - %s' % module)
    if args.list:
        return 0

    env = dict(os.environ)
    env.setdefault('EVE_SKIP_IMPORT_MIGRATIONS', '1')
    env.setdefault('PYTHONIOENCODING', 'utf-8')
    started = time.perf_counter()
    spent = 0.0
    for module in modules:
        if budget and spent > budget:
            print('\nbudget of %ss exhausted; stopping before %s' % (budget, module))
            break
        module_started = time.perf_counter()
        result = subprocess.run([sys.executable, '-m', 'unittest', module],
                                cwd=REPO_ROOT, env=env, capture_output=True, text=True)
        elapsed = time.perf_counter() - module_started
        spent = time.perf_counter() - started
        tail = [line for line in result.stdout.splitlines()
                if line.startswith(('Ran ', 'OK', 'FAILED', 'ERROR:', 'FAIL:'))]
        status = 'ok' if result.returncode == 0 else 'FAIL'
        print('%-58s %-4s %5.1fs  %s' % (module, status, elapsed,
                                         ' | '.join(tail[-2:]) if tail else ''))
        if result.returncode != 0:
            # Fail fast: the first red module is the one to debug, at the cheapest tier.
            print('\n--- %s failed; stopping (fail-fast) ---' % module)
            print(result.stdout[-4000:])
            print(result.stderr[-2000:])
            return 1
    print('\nTier %d green in %.1fs' % (args.tier, time.perf_counter() - started))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
