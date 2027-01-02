<?php
declare(strict_types=1);

/**
 * Social Warroom 11-channel overview loader, validator, SQLite live-stats merger,
 * and XSS-safe server-side HTML renderer.
 *
 * Strictly read-only: reads a credential-free JSON snapshot (`SOCIAL_WARROOM_SNAPSHOT_PATH`,
 * default `data/warroom_snapshot.json`) and merges live SQLite `scheduled` / `pending_approval`
 * metrics from this platform without ever throwing HTTP 500 or coercing missing values to 0.
 */

require_once __DIR__ . '/html.php';

const SOCIAL_WARROOM_SCHEMA_VERSION = 'social_warroom/v1';
const SOCIAL_WARROOM_STALE_MAX_AGE_SECONDS = 86400; // 24 hours
const SOCIAL_WARROOM_MAX_FUTURE_SKEW_SECONDS = 300; // 5 minutes

const SOCIAL_WARROOM_VALID_STATUSES = [
    'ok',
    'token_expiring',
    'auth_failed',
    'error',
    'unknown',
];

const SOCIAL_WARROOM_VALID_PLATFORMS = [
    'fb',
    'ig',
    'threads',
    'telegram',
    'discord',
    'linkedin',
    'whatsapp',
    'x',
    'youtube',
];

/**
 * Canonical 11-channel catalog: 9 association channels + 2 Pray4Kids channels.
 *
 * @return list<array{
 *   id: string,
 *   name: string,
 *   platform: string,
 *   group: string,
 *   scheduler_channel_key: ?string
 * }>
 */
function social_warroom_default_channels(): array
{
    return [
        [
            'id' => 'ccnda_fb',
            'name' => '協會 Facebook',
            'platform' => 'fb',
            'group' => 'association',
            'scheduler_channel_key' => 'main',
        ],
        [
            'id' => 'ccnda_ig',
            'name' => '協會 Instagram',
            'platform' => 'ig',
            'group' => 'association',
            'scheduler_channel_key' => 'main',
        ],
        [
            'id' => 'ccnda_threads',
            'name' => '協會 Threads',
            'platform' => 'threads',
            'group' => 'association',
            'scheduler_channel_key' => null,
        ],
        [
            'id' => 'ccnda_tg',
            'name' => '協會 Telegram',
            'platform' => 'telegram',
            'group' => 'association',
            'scheduler_channel_key' => null,
        ],
        [
            'id' => 'ccnda_discord',
            'name' => '協會 Discord',
            'platform' => 'discord',
            'group' => 'association',
            'scheduler_channel_key' => null,
        ],
        [
            'id' => 'ccnda_linkedin',
            'name' => '協會 LinkedIn',
            'platform' => 'linkedin',
            'group' => 'association',
            'scheduler_channel_key' => null,
        ],
        [
            'id' => 'ccnda_whatsapp',
            'name' => '協會 WhatsApp',
            'platform' => 'whatsapp',
            'group' => 'association',
            'scheduler_channel_key' => null,
        ],
        [
            'id' => 'ccnda_x',
            'name' => '協會 X',
            'platform' => 'x',
            'group' => 'association',
            'scheduler_channel_key' => null,
        ],
        [
            'id' => 'ccnda_youtube',
            'name' => '協會 YouTube',
            'platform' => 'youtube',
            'group' => 'association',
            'scheduler_channel_key' => null,
        ],
        [
            'id' => 'pray4kids_fb',
            'name' => '為孩子禱告 Facebook',
            'platform' => 'fb',
            'group' => 'pray4kids',
            'scheduler_channel_key' => 'prayer',
        ],
        [
            'id' => 'pray4kids_ig',
            'name' => '為孩子禱告 Instagram',
            'platform' => 'ig',
            'group' => 'pray4kids',
            'scheduler_channel_key' => 'prayer',
        ],
    ];
}

function social_warroom_normalize_platform(mixed $raw, string $fallback = 'fb'): string
{
    if (!is_string($raw)) {
        return $fallback;
    }
    $clean = strtolower(trim($raw));
    $aliases = [
        'facebook' => 'fb',
        'instagram' => 'ig',
        'tg' => 'telegram',
        'twitter' => 'x',
        'yt' => 'youtube',
    ];
    if (isset($aliases[$clean])) {
        $clean = $aliases[$clean];
    }
    return in_array($clean, SOCIAL_WARROOM_VALID_PLATFORMS, true) ? $clean : $fallback;
}

function social_warroom_normalize_status(mixed $raw): string
{
    if (!is_string($raw)) {
        return 'unknown';
    }
    $clean = strtolower(trim($raw));
    return in_array($clean, SOCIAL_WARROOM_VALID_STATUSES, true) ? $clean : 'unknown';
}

function social_warroom_sanitize_text(mixed $raw, int $maxLen = 500): ?string
{
    if (!is_string($raw)) {
        return null;
    }
    $clean = str_replace(["\0", "\r\n", "\r"], ['', "\n", "\n"], $raw);
    $clean = trim($clean);
    if ($clean === '') {
        return null;
    }
    if (mb_strlen($clean, 'UTF-8') > $maxLen) {
        return mb_substr($clean, 0, $maxLen, 'UTF-8');
    }
    return $clean;
}

/**
 * Strict URL whitelist: only http:// or https:// with valid host and no control/whitespace chars.
 */
function social_warroom_sanitize_url(mixed $raw): ?string
{
    if (!is_string($raw)) {
        return null;
    }
    $url = trim($raw);
    if ($url === '' || strlen($url) > 2048) {
        return null;
    }
    if (preg_match('/[\x00-\x1F\x7F\s]/', $url) === 1) {
        return null;
    }
    if (preg_match('#^https?://#i', $url) !== 1) {
        return null;
    }
    if (filter_var($url, FILTER_VALIDATE_URL) === false) {
        return null;
    }
    $parts = parse_url($url);
    if (!is_array($parts)) {
        return null;
    }
    $scheme = strtolower((string) ($parts['scheme'] ?? ''));
    $host = (string) ($parts['host'] ?? '');
    if (!in_array($scheme, ['http', 'https'], true) || $host === '') {
        return null;
    }
    return $url;
}

/**
 * Strictly accept non-negative integer values; never coerce null/string/bool/negative to 0.
 */
function social_warroom_parse_non_negative_int(mixed $raw): ?int
{
    if (!is_int($raw) || $raw < 0) {
        return null;
    }
    return $raw;
}

/**
 * Strictly accept boolean values; never coerce null/string/int to false.
 */
function social_warroom_parse_nullable_bool(mixed $raw): ?bool
{
    return is_bool($raw) ? $raw : null;
}

function social_warroom_parse_finite_float(mixed $raw): ?float
{
    if (is_int($raw)) {
        return (float) $raw;
    }
    if (is_float($raw) && is_finite($raw)) {
        return round($raw, 1);
    }
    return null;
}

/**
 * Parse `engagement_7d` accepting either a non-negative int or an object
 * (`{total, delta_pct, trend, label}`) without ever inventing 0.
 *
 * @return array{total: ?int, delta_pct: ?float, trend: ?string, label: ?string}
 */
function social_warroom_parse_engagement_7d(mixed $raw, mixed $topDeltaPct = null, mixed $topTrend = null): array
{
    $total = null;
    $deltaPct = social_warroom_parse_finite_float($topDeltaPct);
    $trend = is_string($topTrend) && in_array(strtolower(trim($topTrend)), ['up', 'down', 'flat'], true)
        ? strtolower(trim($topTrend))
        : null;
    $label = null;

    if (is_int($raw) && $raw >= 0) {
        $total = $raw;
    } elseif (is_array($raw) && !array_is_list($raw)) {
        $total = social_warroom_parse_non_negative_int($raw['total'] ?? null);
        if (array_key_exists('delta_pct', $raw)) {
            $deltaPct = social_warroom_parse_finite_float($raw['delta_pct']);
        }
        if (isset($raw['trend']) && is_string($raw['trend'])) {
            $t = strtolower(trim($raw['trend']));
            if (in_array($t, ['up', 'down', 'flat'], true)) {
                $trend = $t;
            }
        }
        $label = social_warroom_sanitize_text($raw['label'] ?? null, 80);
    }

    if ($trend === null && $deltaPct !== null) {
        if ($deltaPct > 0.0) {
            $trend = 'up';
        } elseif ($deltaPct < 0.0) {
            $trend = 'down';
        } else {
            $trend = 'flat';
        }
    }

    return [
        'total' => $total,
        'delta_pct' => $deltaPct,
        'trend' => $trend,
        'label' => $label,
    ];
}

/**
 * Parse ISO8601 timestamp. When `$requireTimezoneOffset` is true (used for `generated_at`),
 * an explicit `Z` or `±HH:MM` offset is mandatory.
 */
function social_warroom_parse_iso_datetime(mixed $raw, DateTimeZone $tz, bool $requireTimezoneOffset = false): ?DateTimeImmutable
{
    if (!is_string($raw)) {
        return null;
    }
    $clean = trim($raw);
    if ($clean === '') {
        return null;
    }

    $withOffsetPattern = '/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})$/';
    if (preg_match($withOffsetPattern, $clean) === 1) {
        try {
            $dt = new DateTimeImmutable($clean);
            return $dt->setTimezone($tz);
        } catch (Throwable) {
            return null;
        }
    }

    if ($requireTimezoneOffset) {
        return null;
    }

    $localPattern = '/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?$/';
    if (preg_match($localPattern, $clean) === 1) {
        $norm = str_replace(' ', 'T', $clean);
        if (strlen($norm) === 16) {
            $norm .= ':00';
        }
        $dt = DateTimeImmutable::createFromFormat('Y-m-d\TH:i:s', $norm, $tz);
        if ($dt !== false && $dt->format('Y-m-d\TH:i:s') === $norm) {
            return $dt;
        }
    }

    return null;
}

/**
 * Query live SQLite post & target statistics (strictly read-only).
 *
 * @return array{
 *   scheduled_posts_count: int,
 *   pending_approval_posts_count: int,
 *   draft_posts_count: int,
 *   failed_posts_count: int,
 *   by_target: array<string, array{
 *     scheduled_count: int,
 *     pending_approval_count: int,
 *     failed_count: int,
 *     last_published_at: ?string
 *   }>
 * }
 */
function social_warroom_query_platform_live(PDO $pdo): array
{
    $counts = [
        'scheduled_posts_count' => 0,
        'pending_approval_posts_count' => 0,
        'draft_posts_count' => 0,
        'failed_posts_count' => 0,
    ];

    $stmtPosts = $pdo->query(
        'SELECT status, COUNT(*) AS cnt FROM social_posts GROUP BY status'
    );
    if ($stmtPosts !== false) {
        foreach ($stmtPosts->fetchAll() as $row) {
            $st = (string) ($row['status'] ?? '');
            $cnt = (int) ($row['cnt'] ?? 0);
            if ($st === 'scheduled') {
                $counts['scheduled_posts_count'] = $cnt;
            } elseif ($st === 'pending_approval') {
                $counts['pending_approval_posts_count'] = $cnt;
            } elseif ($st === 'draft') {
                $counts['draft_posts_count'] = $cnt;
            } elseif ($st === 'failed' || $st === 'partial_failed') {
                $counts['failed_posts_count'] += $cnt;
            }
        }
    }

    $byTarget = [];
    $stmtTargets = $pdo->query(
        "SELECT
            t.channel_key,
            t.platform,
            SUM(CASE WHEN p.status = 'scheduled' AND t.target_status = 'pending' THEN 1 ELSE 0 END) AS scheduled_cnt,
            SUM(CASE WHEN p.status = 'pending_approval' THEN 1 ELSE 0 END) AS pending_cnt,
            SUM(CASE WHEN t.target_status = 'failed' THEN 1 ELSE 0 END) AS failed_cnt,
            MAX(CASE WHEN t.target_status = 'published' AND t.published_at != '' THEN t.published_at ELSE NULL END) AS last_pub
         FROM social_post_targets t
         INNER JOIN social_posts p ON p.id = t.post_id
         GROUP BY t.channel_key, t.platform"
    );
    if ($stmtTargets !== false) {
        foreach ($stmtTargets->fetchAll() as $row) {
            $chKey = (string) ($row['channel_key'] ?? '');
            $plat = (string) ($row['platform'] ?? '');
            if ($chKey === '' || $plat === '') {
                continue;
            }
            $lastPub = isset($row['last_pub']) && is_string($row['last_pub']) && trim($row['last_pub']) !== ''
                ? trim($row['last_pub'])
                : null;
            $byTarget["{$chKey}:{$plat}"] = [
                'scheduled_count' => (int) ($row['scheduled_cnt'] ?? 0),
                'pending_approval_count' => (int) ($row['pending_cnt'] ?? 0),
                'failed_count' => (int) ($row['failed_cnt'] ?? 0),
                'last_published_at' => $lastPub,
                'last_published_url' => null,
            ];
        }
    }

    // Populate last_published_url from the most recent published target row (when remote_post_url exists)
    $cols = [];
    $pragma = $pdo->query('PRAGMA table_info(social_post_targets)');
    if ($pragma !== false) {
        foreach ($pragma->fetchAll() as $col) {
            $cols[(string) ($col['name'] ?? '')] = true;
        }
    }
    if (isset($cols['remote_post_url'])) {
        $stmtUrls = $pdo->query(
            "SELECT channel_key, platform, remote_post_url
             FROM social_post_targets
             WHERE target_status = 'published' AND published_at != '' AND TRIM(COALESCE(remote_post_url, '')) != ''
             ORDER BY published_at DESC, id DESC"
        );
        if ($stmtUrls !== false) {
            foreach ($stmtUrls->fetchAll() as $uRow) {
                $tk = ((string) ($uRow['channel_key'] ?? '')) . ':' . ((string) ($uRow['platform'] ?? ''));
                if (isset($byTarget[$tk]) && $byTarget[$tk]['last_published_url'] === null) {
                    $safeUrl = social_warroom_sanitize_url($uRow['remote_post_url'] ?? null);
                    if ($safeUrl !== null) {
                        $byTarget[$tk]['last_published_url'] = $safeUrl;
                    }
                }
            }
        }
    }

    return [
        'scheduled_posts_count' => $counts['scheduled_posts_count'],
        'pending_approval_posts_count' => $counts['pending_approval_posts_count'],
        'draft_posts_count' => $counts['draft_posts_count'],
        'failed_posts_count' => $counts['failed_posts_count'],
        'by_target' => $byTarget,
    ];
}

/**
 * Derive live platform stats directly from an in-memory posts array (used when
 * `social_render_main_page()` is invoked without a precomputed warroom payload).
 *
 * @param list<array<string, mixed>> $posts
 * @return array<string, mixed>
 */
function social_warroom_live_from_posts(array $posts): array
{
    $scheduled = 0;
    $pending = 0;
    $draft = 0;
    $failed = 0;
    $byTarget = [];

    foreach ($posts as $p) {
        $st = (string) ($p['status'] ?? '');
        if ($st === 'scheduled') {
            $scheduled++;
        } elseif ($st === 'pending_approval') {
            $pending++;
        } elseif ($st === 'draft') {
            $draft++;
        } elseif ($st === 'failed' || $st === 'partial_failed') {
            $failed++;
        }

        foreach (($p['targets'] ?? []) as $t) {
            if (!is_array($t)) {
                continue;
            }
            $chKey = (string) ($t['channel_key'] ?? '');
            $plat = (string) ($t['platform'] ?? '');
            if ($chKey === '' || $plat === '') {
                continue;
            }
            $tk = "{$chKey}:{$plat}";
            if (!isset($byTarget[$tk])) {
                $byTarget[$tk] = [
                    'scheduled_count' => 0,
                    'pending_approval_count' => 0,
                    'failed_count' => 0,
                    'last_published_at' => null,
                ];
            }
            $tst = (string) ($t['target_status'] ?? '');
            if ($st === 'scheduled' && $tst === 'pending') {
                $byTarget[$tk]['scheduled_count']++;
            }
            if ($st === 'pending_approval') {
                $byTarget[$tk]['pending_approval_count']++;
            }
            if ($tst === 'failed') {
                $byTarget[$tk]['failed_count']++;
            }
            $pubAt = isset($t['published_at']) && is_string($t['published_at']) ? trim($t['published_at']) : '';
            if ($tst === 'published' && $pubAt !== '') {
                if ($byTarget[$tk]['last_published_at'] === null || $pubAt > $byTarget[$tk]['last_published_at']) {
                    $byTarget[$tk]['last_published_at'] = $pubAt;
                }
            }
        }
    }

    return [
        'scheduled_posts_count' => $scheduled,
        'pending_approval_posts_count' => $pending,
        'draft_posts_count' => $draft,
        'failed_posts_count' => $failed,
        'by_target' => $byTarget,
    ];
}

/**
 * Load & validate snapshot file and merge with live platform statistics.
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $live
 * @return array<string, mixed>
 */
function social_warroom_build_payload(array $config, array $live, ?DateTimeImmutable $now = null): array
{
    $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));
    $nowDt = ($now ?? new DateTimeImmutable('now', $tz))->setTimezone($tz);

    $warroomCfg = is_array($config['warroom'] ?? null) ? $config['warroom'] : [];
    $snapshotPath = (string) ($warroomCfg['snapshot_path'] ?? '');
    if ($snapshotPath === '') {
        $root = (string) ($config['repo_root'] ?? dirname(__DIR__));
        $snapshotPath = rtrim($root, "/\\") . DIRECTORY_SEPARATOR . 'data' . DIRECTORY_SEPARATOR . 'warroom_snapshot.json';
    }
    $staleMaxAge = (int) ($warroomCfg['stale_max_age_seconds'] ?? SOCIAL_WARROOM_STALE_MAX_AGE_SECONDS);
    $maxFutureSkew = (int) ($warroomCfg['max_future_skew_seconds'] ?? SOCIAL_WARROOM_MAX_FUTURE_SKEW_SECONDS);

    $snapshotState = 'missing';
    $snapshotError = null;
    $staleReason = null;
    $genDt = null;
    $generatedAtIso = null;
    $ageSeconds = null;
    $weekLabel = null;
    $weeklySummary = null;
    $snapById = [];
    $snapOrder = [];

    if (file_exists($snapshotPath)) {
        if (!is_file($snapshotPath) || !is_readable($snapshotPath)) {
            $snapshotState = 'invalid';
            $snapshotError = 'snapshot_unreadable';
        } else {
            $raw = @file_get_contents($snapshotPath);
            if ($raw === false) {
                $snapshotState = 'invalid';
                $snapshotError = 'snapshot_unreadable';
            } else {
                try {
                    $decoded = json_decode($raw, true, 64, JSON_THROW_ON_ERROR);
                } catch (JsonException) {
                    $decoded = null;
                    $snapshotState = 'invalid';
                    $snapshotError = 'invalid_json';
                }

                if ($snapshotError === null) {
                    if (!is_array($decoded) || array_is_list($decoded)) {
                        $snapshotState = 'invalid';
                        $snapshotError = 'invalid_root';
                    } elseif (($decoded['schema_version'] ?? null) !== SOCIAL_WARROOM_SCHEMA_VERSION) {
                        $snapshotState = 'invalid';
                        $snapshotError = 'invalid_schema_version';
                    } else {
                        $genDt = social_warroom_parse_iso_datetime($decoded['generated_at'] ?? null, $tz, true);
                        if ($genDt === null) {
                            $snapshotState = 'invalid';
                            $snapshotError = 'invalid_generated_at';
                        } elseif (!isset($decoded['channels']) || !is_array($decoded['channels']) || !array_is_list($decoded['channels'])) {
                            $snapshotState = 'invalid';
                            $snapshotError = 'invalid_channels';
                        } else {
                            $entriesValid = true;
                            $parsedEntries = [];
                            $parsedOrder = [];
                            foreach ($decoded['channels'] as $entry) {
                                if (!is_array($entry) || array_is_list($entry)) {
                                    $entriesValid = false;
                                    break;
                                }
                                $cid = isset($entry['id']) && is_string($entry['id']) ? trim($entry['id']) : '';
                                if ($cid === '' || !preg_match('/^[a-z0-9_-]{1,64}$/i', $cid)) {
                                    $entriesValid = false;
                                    break;
                                }
                                $normId = strtolower($cid);
                                if (!isset($parsedEntries[$normId])) {
                                    $parsedOrder[] = $normId;
                                }
                                $parsedEntries[$normId] = $entry;
                            }

                            if (!$entriesValid) {
                                $snapshotState = 'invalid';
                                $snapshotError = 'invalid_channel_entry';
                            } else {
                                $generatedAtIso = $genDt->format(DateTimeInterface::ATOM);
                                $ageSeconds = $nowDt->getTimestamp() - $genDt->getTimestamp();
                                if ($ageSeconds > $staleMaxAge) {
                                    $snapshotState = 'stale';
                                    $staleReason = 'expired';
                                } elseif ($ageSeconds < -$maxFutureSkew) {
                                    $snapshotState = 'stale';
                                    $staleReason = 'future';
                                } else {
                                    $snapshotState = 'ok';
                                }
                                $weekLabel = social_warroom_sanitize_text($decoded['week_label'] ?? null, 80);
                                $weeklySummary = social_warroom_sanitize_text($decoded['weekly_summary'] ?? null, 1200);
                                $snapById = $parsedEntries;
                                $snapOrder = $parsedOrder;
                            }
                        }
                    }
                }
            }
        }
    }

    $channelsByKey = is_array($config['channels_by_key'] ?? null) ? $config['channels_by_key'] : [];
    $liveByTarget = is_array($live['by_target'] ?? null) ? $live['by_target'] : [];
    $snapshotUsable = ($snapshotState === 'ok' || $snapshotState === 'stale');
    // M1：只有快照狀態為 ok 且 generated_at（換算台灣時間 UTC+8）與今天同一天，才採信快照的 missing_today；
    // 過期（stale）或跨日（例如昨晚 23:00 產、今早 09:00 讀）一律降為 null，嚴禁以舊 false 偽裝今日已發。
    $taipeiTz = new DateTimeZone('Asia/Taipei');
    $todaySnapshotValid = (
        $snapshotState === 'ok'
        && $genDt !== null
        && $genDt->setTimezone($taipeiTz)->format('Y-m-d') === $nowDt->setTimezone($taipeiTz)->format('Y-m-d')
    );

    $buildChannel = static function (array $base, ?array $snap) use ($channelsByKey, $liveByTarget, $tz, $todaySnapshotValid): array {
        $id = $base['id'];
        $platform = social_warroom_normalize_platform($snap['platform'] ?? null, $base['platform']);
        $name = social_warroom_sanitize_text($snap['name'] ?? null, 80) ?? $base['name'];
        $group = (isset($snap['group']) && is_string($snap['group']) && in_array(strtolower(trim($snap['group'])), ['association', 'pray4kids', 'other'], true))
            ? strtolower(trim($snap['group']))
            : $base['group'];

        $schedKey = $base['scheduler_channel_key'];
        if (isset($snap['scheduler_channel_key']) && is_string($snap['scheduler_channel_key'])) {
            $cand = trim($snap['scheduler_channel_key']);
            if ($cand !== '' && preg_match('/^[a-z0-9_-]{1,32}$/', $cand) === 1) {
                $schedKey = $cand;
            }
        }

        $targetKey = ($schedKey !== null && in_array($platform, ['fb', 'ig', 'threads', 'telegram', 'discord'], true))
            ? "{$schedKey}:{$platform}"
            : null;
        $isPlatformManaged = false;
        if ($targetKey !== null) {
            if (isset($liveByTarget[$targetKey])) {
                $isPlatformManaged = true;
            } elseif (isset($channelsByKey[$schedKey])) {
                $cfgCh = $channelsByKey[$schedKey];
                $enabledFlag = !empty($cfgCh["{$platform}_enabled"]);
                if ($enabledFlag) {
                    $isPlatformManaged = true;
                }
            }
        }

        $platformScheduled = $isPlatformManaged ? (int) ($liveByTarget[$targetKey]['scheduled_count'] ?? 0) : null;
        $platformPending = $isPlatformManaged ? (int) ($liveByTarget[$targetKey]['pending_approval_count'] ?? 0) : null;
        $platformLastPub = $isPlatformManaged ? ($liveByTarget[$targetKey]['last_published_at'] ?? null) : null;
        $platformLastUrl = $isPlatformManaged ? social_warroom_sanitize_url($liveByTarget[$targetKey]['last_published_url'] ?? null) : null;

        $snapScheduled = $snap !== null ? social_warroom_parse_non_negative_int($snap['scheduled_count'] ?? null) : null;
        $snapPending = $snap !== null ? social_warroom_parse_non_negative_int($snap['pending_approval_count'] ?? null) : null;

        if ($platformScheduled !== null && $snapScheduled !== null) {
            $mergedScheduled = $platformScheduled + $snapScheduled;
        } elseif ($platformScheduled !== null) {
            $mergedScheduled = $platformScheduled;
        } elseif ($snapScheduled !== null) {
            $mergedScheduled = $snapScheduled;
        } else {
            $mergedScheduled = null;
        }

        if ($platformPending !== null && $snapPending !== null) {
            $mergedPending = $platformPending + $snapPending;
        } elseif ($platformPending !== null) {
            $mergedPending = $platformPending;
        } elseif ($snapPending !== null) {
            $mergedPending = $snapPending;
        } else {
            $mergedPending = null;
        }

        $snapLastPostDt = $snap !== null ? social_warroom_parse_iso_datetime($snap['last_post_at'] ?? null, $tz, false) : null;
        $platLastPostDt = $platformLastPub !== null ? social_warroom_parse_iso_datetime($platformLastPub, $tz, false) : null;
        $snapLastPostUrl = $snap !== null ? social_warroom_sanitize_url($snap['last_post_url'] ?? null) : null;

        $lastPostAt = null;
        $lastPostUrl = null;
        if ($snapLastPostDt !== null && $platLastPostDt !== null) {
            if ($platLastPostDt->getTimestamp() > $snapLastPostDt->getTimestamp()) {
                $lastPostAt = $platLastPostDt->format(DateTimeInterface::ATOM);
                $lastPostUrl = $platformLastUrl;
            } else {
                $lastPostAt = $snapLastPostDt->format(DateTimeInterface::ATOM);
                $lastPostUrl = $snapLastPostUrl;
            }
        } elseif ($snapLastPostDt !== null) {
            $lastPostAt = $snapLastPostDt->format(DateTimeInterface::ATOM);
            $lastPostUrl = $snapLastPostUrl;
        } elseif ($platLastPostDt !== null) {
            $lastPostAt = $platLastPostDt->format(DateTimeInterface::ATOM);
            $lastPostUrl = $platformLastUrl;
        } else {
            $lastPostUrl = $snapLastPostUrl;
        }

        $eng = $snap !== null
            ? social_warroom_parse_engagement_7d(
                $snap['engagement_7d'] ?? null,
                $snap['engagement_7d_delta_pct'] ?? null,
                $snap['engagement_7d_trend'] ?? null
            )
            : ['total' => null, 'delta_pct' => null, 'trend' => null, 'label' => null];

        return [
            'id' => $id,
            'name' => $name,
            'platform' => $platform,
            'group' => $group,
            'is_platform_managed' => $isPlatformManaged,
            'scheduler_channel_key' => $isPlatformManaged ? $schedKey : null,
            'in_snapshot' => $snap !== null,
            'owner' => $snap !== null ? social_warroom_sanitize_text($snap['owner'] ?? null, 80) : null,
            'status' => $snap !== null ? social_warroom_normalize_status($snap['status'] ?? null) : 'unknown',
            'status_note' => $snap !== null ? social_warroom_sanitize_text($snap['status_note'] ?? null, 200) : null,
            'last_post_at' => $lastPostAt,
            'last_post_url' => $lastPostUrl,
            'last_post_title' => $snap !== null ? social_warroom_sanitize_text($snap['last_post_title'] ?? null, 120) : null,
            'missing_today' => ($snap !== null && $todaySnapshotValid)
                ? social_warroom_parse_nullable_bool($snap['missing_today'] ?? null)
                : null,
            'scheduled_count' => $mergedScheduled,
            'pending_approval_count' => $mergedPending,
            'platform_scheduled_count' => $platformScheduled,
            'platform_pending_approval_count' => $platformPending,
            'snapshot_scheduled_count' => $snapScheduled,
            'snapshot_pending_approval_count' => $snapPending,
            'followers' => $snap !== null ? social_warroom_parse_non_negative_int($snap['followers'] ?? null) : null,
            'engagement_7d' => $eng['total'],
            'engagement_7d_delta_pct' => $eng['delta_pct'],
            'engagement_7d_trend' => $eng['trend'],
            'engagement_7d_label' => $eng['label'],
            'unread_dm_count' => $snap !== null ? social_warroom_parse_non_negative_int($snap['unread_dm_count'] ?? null) : null,
            'unread_comment_count' => $snap !== null ? social_warroom_parse_non_negative_int($snap['unread_comment_count'] ?? null) : null,
            'weekly_insight' => $snap !== null ? social_warroom_sanitize_text($snap['weekly_insight'] ?? null, 600) : null,
        ];
    };

    $channels = [];
    $seenIds = [];
    foreach (social_warroom_default_channels() as $canon) {
        $cid = $canon['id'];
        $seenIds[$cid] = true;
        $snapEntry = ($snapshotUsable && isset($snapById[$cid])) ? $snapById[$cid] : null;
        $channels[] = $buildChannel($canon, $snapEntry);
    }

    if ($snapshotUsable) {
        foreach ($snapOrder as $extraId) {
            if (isset($seenIds[$extraId])) {
                continue;
            }
            $entry = $snapById[$extraId];
            $channels[] = $buildChannel([
                'id' => $extraId,
                'name' => $extraId,
                'platform' => social_warroom_normalize_platform($entry['platform'] ?? null, 'fb'),
                'group' => 'other',
                'scheduler_channel_key' => null,
            ], $entry);
        }
    }

    // Aggregate KPIs strictly respecting three-state / no-fake-0 semantics
    $assocTotal = 0;
    $assocPosted = 0;
    $assocMissing = 0;
    $assocUnknown = 0;
    $prayTotal = 0;
    $missingNames = [];
    $statusCounts = [
        'ok' => 0,
        'token_expiring' => 0,
        'auth_failed' => 0,
        'error' => 0,
        'unknown' => 0,
    ];
    $dmSum = 0;
    $dmKnown = 0;
    $commentSum = 0;
    $commentKnown = 0;
    $weeklyInsightsCount = 0;

    foreach ($channels as $ch) {
        $st = (string) $ch['status'];
        if (isset($statusCounts[$st])) {
            $statusCounts[$st]++;
        }
        if ($ch['group'] === 'association') {
            $assocTotal++;
            if ($ch['missing_today'] === false) {
                $assocPosted++;
            } elseif ($ch['missing_today'] === true) {
                $assocMissing++;
            } else {
                $assocUnknown++;
            }
        } elseif ($ch['group'] === 'pray4kids') {
            $prayTotal++;
        }
        if ($ch['missing_today'] === true) {
            $missingNames[] = $ch['name'];
        }
        if ($ch['unread_dm_count'] !== null) {
            $dmSum += $ch['unread_dm_count'];
            $dmKnown++;
        }
        if ($ch['unread_comment_count'] !== null) {
            $commentSum += $ch['unread_comment_count'];
            $commentKnown++;
        }
        if ($ch['weekly_insight'] !== null) {
            $weeklyInsightsCount++;
        }
    }

    $assocAllPosted = null;
    if ($assocTotal > 0 && $assocPosted === $assocTotal) {
        $assocAllPosted = true;
    } elseif ($assocMissing > 0) {
        $assocAllPosted = false;
    }

    return [
        'schema_version' => SOCIAL_WARROOM_SCHEMA_VERSION,
        'snapshot_state' => $snapshotState, // 'ok' | 'stale' | 'missing' | 'invalid'
        'snapshot_error' => $snapshotError,
        'stale_reason' => $staleReason, // 'expired' | 'future' | null
        'generated_at' => $generatedAtIso,
        'age_seconds' => $ageSeconds,
        'evaluated_at' => $nowDt->format(DateTimeInterface::ATOM),
        'week_label' => $weekLabel,
        'weekly_summary' => $weeklySummary,
        'summary' => [
            'total_channels' => count($channels),
            'today_snapshot_valid' => $todaySnapshotValid,
            'association_total' => $assocTotal,
            'pray4kids_total' => $prayTotal,
            'association_posted_today' => $assocPosted,
            'association_missing_today' => $assocMissing,
            'association_unknown_today' => $assocUnknown,
            'association_all_posted_today' => $assocAllPosted,
            'missing_today_channels' => $missingNames,
            'platform_scheduled_posts' => (int) ($live['scheduled_posts_count'] ?? 0),
            'platform_pending_approval_posts' => (int) ($live['pending_approval_posts_count'] ?? 0),
            'platform_draft_posts' => (int) ($live['draft_posts_count'] ?? 0),
            'platform_failed_posts' => (int) ($live['failed_posts_count'] ?? 0),
            'status_counts' => $statusCounts,
            'attention_channels_count' => $statusCounts['token_expiring'] + $statusCounts['auth_failed'] + $statusCounts['error'],
            'unread_dm_total' => $dmKnown > 0 ? $dmSum : null,
            'unread_dm_known_channels' => $dmKnown,
            'unread_comment_total' => $commentKnown > 0 ? $commentSum : null,
            'unread_comment_known_channels' => $commentKnown,
            'weekly_insights_count' => $weeklyInsightsCount,
        ],
        'channels' => $channels,
    ];
}

/**
 * Load full warroom payload from snapshot file + live SQLite database.
 *
 * @param array<string, mixed> $config
 * @return array<string, mixed>
 */
function social_warroom_load(array $config, PDO $pdo, ?DateTimeImmutable $now = null): array
{
    $live = social_warroom_query_platform_live($pdo);
    return social_warroom_build_payload($config, $live, $now);
}

/**
 * Load full warroom payload from snapshot file + in-memory posts list.
 *
 * @param array<string, mixed> $config
 * @param list<array<string, mixed>> $posts
 * @return array<string, mixed>
 */
function social_warroom_load_from_posts(array $config, array $posts, ?DateTimeImmutable $now = null): array
{
    $live = social_warroom_live_from_posts($posts);
    return social_warroom_build_payload($config, $live, $now);
}

function social_warroom_format_time_short(?string $iso): string
{
    if ($iso === null || $iso === '') {
        return '—';
    }
    if (strlen($iso) >= 16) {
        return substr($iso, 0, 10) . ' ' . substr($iso, 11, 5);
    }
    return $iso;
}

function social_warroom_platform_label(string $platform): string
{
    return match ($platform) {
        'fb' => 'FB',
        'ig' => 'IG',
        'threads' => 'Threads',
        'telegram' => 'TG',
        'discord' => 'Discord',
        'linkedin' => 'LinkedIn',
        'whatsapp' => 'WhatsApp',
        'x' => 'X',
        'youtube' => 'YouTube',
        default => strtoupper($platform),
    };
}

function social_warroom_status_label(string $status): string
{
    return match ($status) {
        'ok' => '正常',
        'token_expiring' => '權杖將到期',
        'auth_failed' => '認證失敗',
        'error' => '異常',
        default => '未知',
    };
}

function social_warroom_format_count(?int $val, string $nullLabel = '—'): string
{
    if ($val === null) {
        return $nullLabel;
    }
    return number_format($val);
}

/**
 * Server-side HTML renderer for the Warroom Overview tab body (`#warroom-root`).
 * All dynamic strings strictly escaped via `h()`; URLs strictly validated (`http(s)://`).
 *
 * @param array<string, mixed> $warroom
 */
function social_render_warroom_body(array $warroom): string
{
    $state = (string) ($warroom['snapshot_state'] ?? 'missing');
    $staleReason = $warroom['stale_reason'] ?? null;
    $genAt = is_string($warroom['generated_at'] ?? null) ? $warroom['generated_at'] : null;
    $sum = is_array($warroom['summary'] ?? null) ? $warroom['summary'] : [];
    $channels = is_array($warroom['channels'] ?? null) ? $warroom['channels'] : [];
    $weekLabel = is_string($warroom['week_label'] ?? null) ? $warroom['week_label'] : null;
    $weeklySummary = is_string($warroom['weekly_summary'] ?? null) ? $warroom['weekly_summary'] : null;

    ob_start();
    ?>
    <div class="warroom-hd">
      <div>
        <h2>九家社群與為孩子禱告總覽</h2>
        <p class="hint warroom-sub">
          <?php if ($state === 'ok' && $genAt !== null): ?>
            快照更新時間：<?= h(social_warroom_format_time_short($genAt)) ?>（正常）
          <?php elseif ($state === 'stale' && $genAt !== null): ?>
            快照更新時間：<?= h(social_warroom_format_time_short($genAt)) ?>（<?= $staleReason === 'future' ? '時間異常' : '資料過期' ?>）
          <?php elseif ($state === 'invalid'): ?>
            小秘快照格式異常，目前顯示預設 11 家清單與本平台即時排程統計
          <?php else: ?>
            尚未接入小秘快照，目前顯示本平台即時排程統計
          <?php endif; ?>
        </p>
      </div>
      <div class="warroom-actions">
        <button type="button" class="btn btn-secondary btn-sm" id="btn-warroom-refresh">重新整理</button>
      </div>
    </div>

    <?php if ($state === 'missing'): ?>
      <div class="alert alert-info" role="status">
        <strong>尚未接入小秘快照（waiting／missing）：</strong>目前先顯示本平台 SQLite 即時排程與待核可統計；尚未接入之外部指標標示為「—」或「未接入」，不以 0 替代。
      </div>
    <?php elseif ($state === 'invalid'): ?>
      <div class="alert alert-danger" role="alert">
        <strong>快照資料格式異常（invalid）：</strong>請檢查快照 JSON 格式與 <code>schema_version</code>（須為 <code>social_warroom/v1</code>）及 <code>generated_at</code> 時區格式。本平台排程與核可功能不受影響。
      </div>
    <?php elseif ($state === 'stale'): ?>
      <div class="alert alert-warn" role="alert">
        <?php if ($staleReason === 'future'): ?>
          <strong>快照時間異常（stale）：</strong>快照 <code>generated_at</code>（<?= h((string) $genAt) ?>）超前目前時間超過 5 分鐘，請檢查快照產出端系統時鐘。
        <?php else: ?>
          <strong>快照資料過期（stale）：</strong>快照最後更新時間（<?= h(social_warroom_format_time_short($genAt)) ?>）已超過 24 小時，以下外部指標可能非最新狀態，請小秘確認巡檢排程。
        <?php endif; ?>
      </div>
    <?php endif; ?>

    <div class="warroom-kpi-grid" aria-label="社群戰情關鍵指標">
      <div class="kpi-card">
        <div class="kpi-label">今日九家發齊狀態</div>
        <?php
          $allPosted = $sum['association_all_posted_today'] ?? null;
          $assocTotal = (int) ($sum['association_total'] ?? 9);
          $assocPosted = (int) ($sum['association_posted_today'] ?? 0);
          $assocMissing = (int) ($sum['association_missing_today'] ?? 0);
          $missingNames = is_array($sum['missing_today_channels'] ?? null) ? $sum['missing_today_channels'] : [];
        ?>
        <?php if ($allPosted === true): ?>
          <div class="kpi-value kpi-ok"><?= h("{$assocPosted}／{$assocTotal} 已發齊") ?></div>
          <div class="kpi-sub">協會九家今日皆已確認發文</div>
        <?php elseif ($allPosted === false): ?>
          <div class="kpi-value kpi-danger"><?= h("尚缺 {$assocMissing} 家") ?></div>
          <div class="kpi-sub">缺漏：<?= h(implode('、', $missingNames)) ?></div>
        <?php else: ?>
          <?php
            $todayValid = ($sum['today_snapshot_valid'] ?? null) === true;
            if ($assocPosted > 0) {
                $unknownSub = "已確認 {$assocPosted}／{$assocTotal}，其餘未知";
            } elseif ($state === 'stale') {
                $unknownSub = '快照已過期，今日發文狀態未知';
            } elseif ($state === 'ok' && !$todayValid) {
                $unknownSub = '快照為跨日前一日資料，待今日巡檢更新';
            } else {
                $unknownSub = '待接入每日補漏巡檢快照';
            }
          ?>
          <div class="kpi-value kpi-muted">未巡檢／未知</div>
          <div class="kpi-sub"><?= h($unknownSub) ?></div>
        <?php endif; ?>
      </div>

      <div class="kpi-card">
        <div class="kpi-label">本平台排程／待核可（即時）</div>
        <div class="kpi-value">
          <?= h((string) ((int) ($sum['platform_scheduled_posts'] ?? 0))) ?>
          <span class="kpi-sep">／</span>
          <?= h((string) ((int) ($sum['platform_pending_approval_posts'] ?? 0))) ?>
        </div>
        <div class="kpi-sub">
          草稿 <?= h((string) ((int) ($sum['platform_draft_posts'] ?? 0))) ?> 則・失敗 <?= h((string) ((int) ($sum['platform_failed_posts'] ?? 0))) ?> 則
        </div>
      </div>

      <div class="kpi-card">
        <div class="kpi-label">帳號狀態巡檢（<?= h((string) ((int) ($sum['total_channels'] ?? count($channels)))) ?> 家）</div>
        <?php
          $stCounts = is_array($sum['status_counts'] ?? null) ? $sum['status_counts'] : [];
          $attnCount = (int) ($sum['attention_channels_count'] ?? 0);
          $okCount = (int) ($stCounts['ok'] ?? 0);
          $unkCount = (int) ($stCounts['unknown'] ?? 0);
        ?>
        <?php if ($attnCount > 0): ?>
          <div class="kpi-value kpi-danger"><?= h("{$attnCount} 家待處理") ?></div>
          <div class="kpi-sub">正常 <?= h((string) $okCount) ?>・未知 <?= h((string) $unkCount) ?></div>
        <?php elseif ($unkCount > 0): ?>
          <div class="kpi-value kpi-muted"><?= h("正常 {$okCount}・未知 {$unkCount}") ?></div>
          <div class="kpi-sub">尚未回報之帳號維持標示「未知」</div>
        <?php else: ?>
          <div class="kpi-value kpi-ok"><?= h("{$okCount} 家全數正常") ?></div>
          <div class="kpi-sub">無權杖到期或認證異常</div>
        <?php endif; ?>
      </div>

      <div class="kpi-card">
        <div class="kpi-label">待回私訊／留言</div>
        <?php
          $dmTotal = $sum['unread_dm_total'] ?? null;
          $cmTotal = $sum['unread_comment_total'] ?? null;
          $dmKnown = (int) ($sum['unread_dm_known_channels'] ?? 0);
          $cmKnown = (int) ($sum['unread_comment_known_channels'] ?? 0);
        ?>
        <div class="kpi-value<?= ($dmTotal === null && $cmTotal === null) ? ' kpi-muted' : '' ?>">
          <?= h(social_warroom_format_count(is_int($dmTotal) ? $dmTotal : null, '未接入')) ?>
          <span class="kpi-sep">／</span>
          <?= h(social_warroom_format_count(is_int($cmTotal) ? $cmTotal : null, '未接入')) ?>
        </div>
        <div class="kpi-sub">
          <?php if ($dmKnown === 0 && $cmKnown === 0): ?>
            Messenger／IG 未接入時不顯示假 0
          <?php else: ?>
            已回報家數：私訊 <?= h((string) $dmKnown) ?>・留言 <?= h((string) $cmKnown) ?>
          <?php endif; ?>
        </div>
      </div>
    </div>

    <?php if ($weeklySummary !== null): ?>
      <div class="warroom-summary-box">
        <div class="warroom-summary-hd">
          <strong>本週整體觀察摘要</strong>
          <?php if ($weekLabel !== null): ?>
            <span class="badge st-scheduled"><?= h($weekLabel) ?></span>
          <?php endif; ?>
        </div>
        <p class="warroom-summary-body"><?= h($weeklySummary) ?></p>
      </div>
    <?php endif; ?>

    <div class="warroom-filter-bar" role="group" aria-label="總覽頻道篩選">
      <button type="button" class="chip-btn is-active" data-warroom-filter="all" aria-pressed="true">全部（<?= count($channels) ?>）</button>
      <button type="button" class="chip-btn" data-warroom-filter="association" aria-pressed="false">協會九家（<?= h((string) ((int) ($sum['association_total'] ?? 0))) ?>）</button>
      <button type="button" class="chip-btn" data-warroom-filter="pray4kids" aria-pressed="false">為孩子禱告（<?= h((string) ((int) ($sum['pray4kids_total'] ?? 0))) ?>）</button>
      <button type="button" class="chip-btn" data-warroom-filter="attention" aria-pressed="false">僅看異常或缺漏</button>
    </div>

    <?php
      $groups = [
          'association' => '協會九家社群',
          'pray4kids' => '為孩子禱告專頁',
          'other' => '其他社群頻道',
      ];
    ?>
    <?php foreach ($groups as $gKey => $gLabel): ?>
      <?php
        $gChannels = array_values(array_filter(
            $channels,
            static fn(array $c): bool => ($c['group'] ?? 'other') === $gKey
        ));
        if ($gChannels === []) {
            continue;
        }
      ?>
      <div class="warroom-group" data-warroom-group="<?= h($gKey) ?>">
        <h3 class="warroom-group-title"><?= h($gLabel) ?>（<?= count($gChannels) ?>）</h3>
        <div class="warroom-grid">
          <?php foreach ($gChannels as $ch): ?>
            <?php
              $status = (string) ($ch['status'] ?? 'unknown');
              $miss = $ch['missing_today'] ?? null;
              $hasAttention = in_array($status, ['token_expiring', 'auth_failed', 'error'], true) || $miss === true;
              $schedVal = is_int($ch['scheduled_count'] ?? null) ? $ch['scheduled_count'] : null;
              $pendVal = is_int($ch['pending_approval_count'] ?? null) ? $ch['pending_approval_count'] : null;
              $folVal = is_int($ch['followers'] ?? null) ? $ch['followers'] : null;
              $engVal = is_int($ch['engagement_7d'] ?? null) ? $ch['engagement_7d'] : null;
              $engDelta = is_float($ch['engagement_7d_delta_pct'] ?? null) || is_int($ch['engagement_7d_delta_pct'] ?? null)
                  ? (float) $ch['engagement_7d_delta_pct']
                  : null;
              $dmVal = is_int($ch['unread_dm_count'] ?? null) ? $ch['unread_dm_count'] : null;
              $cmVal = is_int($ch['unread_comment_count'] ?? null) ? $ch['unread_comment_count'] : null;
              $postUrl = is_string($ch['last_post_url'] ?? null) ? social_warroom_sanitize_url($ch['last_post_url']) : null;
              $insight = is_string($ch['weekly_insight'] ?? null) ? $ch['weekly_insight'] : null;
              $owner = is_string($ch['owner'] ?? null) ? $ch['owner'] : null;
              $statusNote = is_string($ch['status_note'] ?? null) ? $ch['status_note'] : null;
              $lastTitle = is_string($ch['last_post_title'] ?? null) ? $ch['last_post_title'] : null;
            ?>
            <article
              class="warroom-card<?= $hasAttention ? ' is-attention' : '' ?>"
              data-channel-id="<?= h((string) $ch['id']) ?>"
              data-group="<?= h($gKey) ?>"
              data-attention="<?= $hasAttention ? '1' : '0' ?>"
            >
              <div class="warroom-card-hd">
                <div class="warroom-card-title-wrap">
                  <span class="warroom-plat-tag"><?= h(social_warroom_platform_label((string) ($ch['platform'] ?? ''))) ?></span>
                  <h4 class="warroom-card-name"><?= h((string) ($ch['name'] ?? $ch['id'])) ?></h4>
                </div>
                <span class="badge st-wr-<?= h($status) ?>"><?= h(social_warroom_status_label($status)) ?></span>
              </div>

              <div class="warroom-card-owner">
                <span>負責人：<?= h($owner ?? '未指定') ?></span>
                <?php if ($miss === false): ?>
                  <span class="badge st-miss-no">今日已發</span>
                <?php elseif ($miss === true): ?>
                  <span class="badge st-miss-yes">今日缺漏</span>
                <?php else: ?>
                  <span class="badge st-miss-unknown">今日未巡檢</span>
                <?php endif; ?>
              </div>

              <?php if ($statusNote !== null): ?>
                <div class="warroom-status-note"><?= h($statusNote) ?></div>
              <?php endif; ?>

              <div class="warroom-last-post">
                <span class="warroom-lbl">最近貼文：</span>
                <span><?= h(social_warroom_format_time_short(is_string($ch['last_post_at'] ?? null) ? $ch['last_post_at'] : null)) ?></span>
                <?php if ($postUrl !== null): ?>
                  <a href="<?= h($postUrl) ?>" target="_blank" rel="noopener noreferrer" class="warroom-post-link">查看貼文</a>
                <?php endif; ?>
                <?php if ($lastTitle !== null): ?>
                  <div class="warroom-last-title"><?= h($lastTitle) ?></div>
                <?php endif; ?>
              </div>

              <dl class="warroom-metrics">
                <div class="warroom-metric">
                  <dt>排程／待核可</dt>
                  <dd><?= h(social_warroom_format_count($schedVal, '—')) ?> ／ <?= h(social_warroom_format_count($pendVal, '—')) ?></dd>
                </div>
                <div class="warroom-metric">
                  <dt>追蹤數</dt>
                  <dd><?= h(social_warroom_format_count($folVal, '未接入')) ?></dd>
                </div>
                <div class="warroom-metric">
                  <dt>近 7 日互動</dt>
                  <dd>
                    <?php if ($engVal === null): ?>
                      未接入
                    <?php else: ?>
                      <?= h(number_format($engVal)) ?>
                      <?php if ($engDelta !== null): ?>
                        <span class="warroom-delta <?= $engDelta > 0 ? 'is-up' : ($engDelta < 0 ? 'is-down' : '') ?>">
                          <?= h(($engDelta > 0 ? '+' : '') . number_format($engDelta, 1) . '%') ?>
                        </span>
                      <?php endif; ?>
                    <?php endif; ?>
                  </dd>
                </div>
                <div class="warroom-metric">
                  <dt>待回私訊／留言</dt>
                  <dd>
                    <?php if ($dmVal === null && $cmVal === null): ?>
                      未接入／未知
                    <?php else: ?>
                      <?= h(social_warroom_format_count($dmVal, '未接入')) ?> ／ <?= h(social_warroom_format_count($cmVal, '未接入')) ?>
                    <?php endif; ?>
                  </dd>
                </div>
              </dl>

              <div class="warroom-insight">
                <div class="warroom-insight-lbl">每週觀察與建議</div>
                <?php if ($insight !== null): ?>
                  <p class="warroom-insight-text"><?= h($insight) ?></p>
                <?php else: ?>
                  <p class="warroom-insight-text is-empty">待小秘每週審核更新</p>
                <?php endif; ?>
              </div>
            </article>
          <?php endforeach; ?>
        </div>
      </div>
    <?php endforeach; ?>
    <?php
    return (string) ob_get_clean();
}
