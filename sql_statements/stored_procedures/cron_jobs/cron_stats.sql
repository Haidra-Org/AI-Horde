-- SPDX-FileCopyrightText: 2024 Tazlin <tazlin.on.github@gmail.com>
--
-- SPDX-License-Identifier: AGPL-3.0-or-later

CALL schedule_cron_job('*/5 * * * *', 'compile_imagegen_stats_models');
CALL schedule_cron_job('0-59 * * * *', 'compile_imagegen_stats_totals');
CALL schedule_cron_job('*/5 * * * *', 'compile_textgen_stats_models');
CALL schedule_cron_job('0-59 * * * *', 'compile_textgen_stats_totals');
