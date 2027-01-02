<?php
declare(strict_types=1);

/**
 * SQLite WAL store, post validation, complete W2+W3 approval state machine,
 * post-approval modification guardrails, reschedule/cancel/retry locking,
 * image orphan tracking, and immutable audit log queries.
 */

class SocialValidationException extends RuntimeException
{
    /** @var list<string> */
    public array $errors;

    /**
     * @param list<string> $errors
     */
    public function __construct(array $errors)
    {
        $this->errors = $errors;
        parent::__construct(implode('；', $errors));
    }
}

class SocialConflictException extends RuntimeException
{
}

class SocialNotFoundException extends RuntimeException
{
}

const SOCIAL_LOCKED_EDIT_STATUSES = ['publishing', 'published', 'partial_failed', 'failed', 'cancelled'];
const SOCIAL_SUPPORTED_PLATFORMS = ['fb', 'ig', 'threads', 'telegram', 'discord'];
const SOCIAL_IG_MAX_CHARS = 2200;
const SOCIAL_THREADS_MAX_CHARS = 500;
const SOCIAL_THREADS_MAX_URLS = 5;
const SOCIAL_TELEGRAM_CAPTION_MAX_CHARS = 1024;
const SOCIAL_TELEGRAM_TEXT_MAX_CHARS = 4096;
const SOCIAL_DISCORD_MAX_CHARS = 2000;
const SOCIAL_TITLE_MAX_CHARS = 60;

/**
 * Idempotently migrate legacy `social_post_targets` (v0.5.1 and earlier) to add
 * `remote_post_url` and expand the `platform` CHECK constraint to all 5 API platforms.
 */
function social_ensure_targets_schema(PDO $pdo): void
{
    $tableSql = $pdo->query("SELECT sql FROM sqlite_master WHERE type='table' AND name='social_post_targets'")->fetchColumn();
    if (!is_string($tableSql) || $tableSql === '') {
        return;
    }

    $cols = [];
    $pragma = $pdo->query('PRAGMA table_info(social_post_targets)');
    if ($pragma !== false) {
        foreach ($pragma->fetchAll() as $col) {
            $cols[(string) ($col['name'] ?? '')] = true;
        }
    }

    $hasUrlCol = isset($cols['remote_post_url']);
    $hasAllPlatforms = str_contains($tableSql, "'threads'")
        && str_contains($tableSql, "'telegram'")
        && str_contains($tableSql, "'discord'");

    if ($hasUrlCol && $hasAllPlatforms) {
        return;
    }

    $urlSelect = $hasUrlCol ? 'remote_post_url' : "'' AS remote_post_url";
    $pdo->exec('PRAGMA foreign_keys = OFF;');
    try {
        social_tx($pdo, static function () use ($pdo, $urlSelect): void {
            $pdo->exec(
                "CREATE TABLE social_post_targets_new (
                    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
                    post_id             INTEGER NOT NULL REFERENCES social_posts(id) ON DELETE CASCADE,
                    channel_key         TEXT    NOT NULL,
                    platform            TEXT    NOT NULL CHECK (platform IN ('fb', 'ig', 'threads', 'telegram', 'discord')),
                    target_status       TEXT    NOT NULL CHECK (target_status IN (
                                            'pending',
                                            'dispatching',
                                            'published',
                                            'failed',
                                            'cancelled'
                                        )),
                    idempotency_key     TEXT    NOT NULL UNIQUE,
                    attempt_count       INTEGER NOT NULL DEFAULT 0 CHECK (attempt_count >= 0),
                    remote_container_id TEXT    NOT NULL DEFAULT '',
                    remote_post_id      TEXT    NOT NULL DEFAULT '',
                    remote_post_url     TEXT    NOT NULL DEFAULT '',
                    error_code          TEXT    NOT NULL DEFAULT '',
                    error_message       TEXT    NOT NULL DEFAULT '',
                    published_at        TEXT    NOT NULL DEFAULT '',
                    last_attempt_at     TEXT    NOT NULL DEFAULT ''
                )"
            );
            $pdo->exec(
                "INSERT INTO social_post_targets_new (
                    id, post_id, channel_key, platform, target_status, idempotency_key,
                    attempt_count, remote_container_id, remote_post_id, remote_post_url,
                    error_code, error_message, published_at, last_attempt_at
                )
                SELECT
                    id, post_id, channel_key, platform, target_status, idempotency_key,
                    attempt_count, remote_container_id, remote_post_id, {$urlSelect},
                    error_code, error_message, published_at, last_attempt_at
                FROM social_post_targets"
            );
            $pdo->exec('DROP TABLE social_post_targets');
            $pdo->exec('ALTER TABLE social_post_targets_new RENAME TO social_post_targets');
            $pdo->exec('CREATE INDEX IF NOT EXISTS idx_social_post_targets_post_status ON social_post_targets (post_id, target_status)');
            $pdo->exec('CREATE INDEX IF NOT EXISTS idx_social_post_targets_status ON social_post_targets (target_status)');
        });
    } finally {
        $pdo->exec('PRAGMA foreign_keys = ON;');
    }
}

/**
 * Open SQLite connection in WAL mode and bootstrap `db/schema.sql` if tables do not exist yet.
 *
 * @param array<string, mixed> $config
 */
function social_open_db(array $config): PDO
{
    if (!extension_loaded('pdo_sqlite')) {
        throw new RuntimeException('Server missing required PHP extension: pdo_sqlite');
    }
    $stateDir = (string) $config['state_dir'];
    if (!is_dir($stateDir) && !mkdir($stateDir, 0750, true) && !is_dir($stateDir)) {
        throw new RuntimeException("Failed to create SOCIAL_STATE_DIR: {$stateDir}");
    }

    $dbPath = (string) $config['db_path'];
    $pdo = new PDO('sqlite:' . $dbPath, null, null, [
        PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
        PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
    ]);

    $pdo->exec('PRAGMA journal_mode = WAL;');
    $pdo->exec('PRAGMA busy_timeout = 5000;');
    $pdo->exec('PRAGMA foreign_keys = ON;');

    $exists = $pdo->query("SELECT name FROM sqlite_master WHERE type='table' AND name='social_posts'")->fetchColumn();
    if ($exists === false) {
        $schemaPath = rtrim((string) $config['repo_root'], "/\\") . DIRECTORY_SEPARATOR . 'db' . DIRECTORY_SEPARATOR . 'schema.sql';
        if (!is_file($schemaPath)) {
            throw new RuntimeException("Missing SQLite schema file: {$schemaPath}");
        }
        $sql = file_get_contents($schemaPath);
        if ($sql === false) {
            throw new RuntimeException("Failed to read schema file: {$schemaPath}");
        }
        $pdo->exec($sql);
    } else {
        social_ensure_targets_schema($pdo);
    }

    return $pdo;
}

function social_normalize_body(string $raw): string
{
    $text = str_replace(["\r\n", "\r"], "\n", $raw);
    $lines = explode("\n", $text);
    $lines = array_map(static fn(string $line): string => rtrim($line, " \t"), $lines);
    $joined = implode("\n", $lines);
    $collapsed = preg_replace("/\n{3,}/", "\n\n", $joined);
    return trim($collapsed ?? $joined);
}

/**
 * Execute a callback inside a SQLite `BEGIN IMMEDIATE` transaction with guaranteed ROLLBACK.
 *
 * Note: `pdo_sqlite` does not update `PDO::inTransaction()` when a transaction is started via
 * `PDO::exec('BEGIN IMMEDIATE')`, so an explicit `$began` flag is used instead.
 *
 * @template T
 * @param callable(): T $fn
 * @return T
 */
function social_tx(PDO $pdo, callable $fn): mixed
{
    $pdo->exec('BEGIN IMMEDIATE');
    $began = true;
    try {
        $result = $fn();
        $pdo->exec('COMMIT');
        $began = false;
        return $result;
    } catch (Throwable $e) {
        if ($began) {
            try {
                $pdo->exec('ROLLBACK');
            } catch (Throwable) {
                // Ignore if SQLite already rolled back automatically on a fatal constraint/IO error.
            }
        }
        throw $e;
    }
}

/**
 * Current time formatted as ISO 8601 with microsecond precision and configured timezone offset.
 *
 * @param array<string, mixed> $config
 */
function social_now_iso(array $config): string
{
    $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));
    return (new DateTimeImmutable('now', $tz))->format('Y-m-d\TH:i:s.uP');
}

/**
 * Return a timestamp guaranteed to differ from `$previousIso` for strict optimistic locking.
 *
 * @param array<string, mixed> $config
 */
function social_next_updated_at(array $config, string $previousIso): string
{
    $now = social_now_iso($config);
    if ($now !== $previousIso) {
        return $now;
    }
    try {
        $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));
        return (new DateTimeImmutable($previousIso))->setTimezone($tz)->modify('+1 microsecond')->format('Y-m-d\TH:i:s.uP');
    } catch (Throwable) {
        return $now . '.1';
    }
}

/**
 * @param array<string, mixed> $config
 */
function social_parse_scheduled_at(string $input, array $config): ?string
{
    $clean = trim($input);
    if ($clean === '') {
        return null;
    }
    $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));

    if (preg_match('/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?$/', $clean)) {
        $normalized = str_replace(' ', 'T', $clean);
        if (strlen($normalized) === 16) {
            $normalized .= ':00';
        }
        $dt = DateTimeImmutable::createFromFormat('Y-m-d\TH:i:s', $normalized, $tz);
        if ($dt === false || $dt->format('Y-m-d\TH:i:s') !== $normalized) {
            return null;
        }
        return $dt->format(DateTimeInterface::ATOM);
    }

    if (preg_match('/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})$/', $clean)) {
        try {
            $dt = new DateTimeImmutable($clean);
            return $dt->setTimezone($tz)->format(DateTimeInterface::ATOM);
        } catch (Exception) {
            return null;
        }
    }

    return null;
}

/**
 * Assert that a parsed ISO 8601 scheduled timestamp is strictly in the future
 * relative to the current time in the configured timezone.
 *
 * @param array<string, mixed> $config
 */
function social_assert_future_scheduled_at(
    string $scheduledIso,
    array $config,
    ?DateTimeImmutable $now = null,
    ?string $errorMessage = null
): void {
    $tz = new DateTimeZone((string) ($config['timezone'] ?? 'Asia/Taipei'));
    $parsedIso = social_parse_scheduled_at($scheduledIso, $config);
    if ($parsedIso === null) {
        throw new SocialValidationException(['請提供有效的預定發布日期與時間。']);
    }
    $targetDt = new DateTimeImmutable($parsedIso);
    $nowDt = ($now ?? new DateTimeImmutable('now', $tz))->setTimezone($tz);
    if ($targetDt <= $nowDt) {
        throw new SocialValidationException([
            $errorMessage ?? '預定發布時間不可早於或等於現在，請選擇未來的日期與時間。',
        ]);
    }
}

function social_effective_ig_body(string $body, string $igOverride): string
{
    return $igOverride !== '' ? $igOverride : $body;
}

function social_compose_text_with_link(string $body, string $linkUrl): string
{
    $text = trim($body);
    $link = trim($linkUrl);
    if ($link !== '' && !str_contains($text, $link)) {
        return $text !== '' ? "{$text}\n\n{$link}" : $link;
    }
    return $text;
}

function social_count_distinct_urls(string $text): int
{
    if ($text === '') {
        return 0;
    }
    if (preg_match_all('#https?://[^\s<>"\'\)\]]+#i', $text, $matches) <= 0) {
        return 0;
    }
    $unique = [];
    foreach ($matches[0] as $raw) {
        $clean = rtrim($raw, '.,;:!?。，；：！？');
        if ($clean !== '') {
            $unique[strtolower($clean)] = true;
        }
    }
    return count($unique);
}

function social_is_valid_jpg_url(string $url): bool
{
    if ($url === '') {
        return false;
    }
    if (preg_match('#^https://[^\s]+\.jpg(?:\?[^\s]*)?$#i', $url) === 1) {
        return true;
    }
    if (preg_match('#^media\.php\?key=[A-Za-z0-9%._-]+(?:\.jpg|%2Ejpg)$#i', $url) === 1) {
        return true;
    }
    return false;
}

/**
 * @param array<string, mixed> $payload
 * @param array<string, mixed> $config
 * @return array<string, mixed>
 */
function social_validate_post_payload(array $payload, array $config): array
{
    $errors = [];

    $title = trim((string) ($payload['title'] ?? ''));
    $titleLen = mb_strlen($title, 'UTF-8');
    if ($titleLen === 0) {
        $errors[] = '請填寫日曆顯示標題。';
    } elseif ($titleLen > SOCIAL_TITLE_MAX_CHARS) {
        $errors[] = '日曆顯示標題不可超過 ' . SOCIAL_TITLE_MAX_CHARS . " 字（目前 {$titleLen} 字）。";
    }

    $body = social_normalize_body((string) ($payload['body'] ?? ''));
    if ($body === '') {
        $errors[] = '請填寫貼文文案。';
    }

    $igOverride = social_normalize_body((string) ($payload['ig_body_override'] ?? ''));
    $igOverrideLen = mb_strlen($igOverride, 'UTF-8');
    if ($igOverrideLen > SOCIAL_IG_MAX_CHARS) {
        $errors[] = "IG 專用文案超過 2,200 字上限（目前 {$igOverrideLen} 字）。";
    }

    $linkUrl = trim((string) ($payload['link_url'] ?? ''));
    if ($linkUrl !== '') {
        if (!str_starts_with(strtolower($linkUrl), 'https://') || filter_var($linkUrl, FILTER_VALIDATE_URL) === false) {
            $errors[] = '附加連結必須為有效的 https:// 網址。';
        }
    }

    $imageKey = trim((string) ($payload['image_object_key'] ?? ''));
    $imageUrl = '';
    if ($imageKey !== '') {
        if (!social_is_valid_object_key($imageKey, (string) ($config['media']['prefix'] ?? 'social/'))) {
            $errors[] = '圖片物件鍵值格式無效。';
        } else {
            try {
                $imageUrl = social_build_image_public_url($config, $imageKey);
            } catch (SocialMediaException $e) {
                $errors[] = $e->getMessage();
            }
        }
    }

    $isRoutine = !empty($payload['is_routine']) ? 1 : 0;
    $routineCategory = trim((string) ($payload['routine_category'] ?? ''));
    $validCats = $config['roles']['routine_categories_by_key'] ?? [];
    if ($isRoutine === 1) {
        if ($routineCategory === '' || !array_key_exists($routineCategory, $validCats)) {
            $errors[] = '例行貼文必須選擇有效的例行類別。';
        }
    } else {
        $routineCategory = '';
    }

    $scheduledAt = social_parse_scheduled_at((string) ($payload['scheduled_at'] ?? ''), $config);
    if ($scheduledAt === null) {
        $errors[] = '請提供有效的預定發布日期與時間。';
    }

    $rawTargets = $payload['targets'] ?? [];
    if (!is_array($rawTargets)) {
        $rawTargets = [];
    }
    $channelsByKey = $config['channels_by_key'] ?? [];
    $targets = [];
    $seen = [];
    $selectedPlatforms = [];

    foreach ($rawTargets as $item) {
        $chKey = '';
        $platform = '';
        if (is_string($item) && str_contains($item, ':')) {
            [$chKey, $platform] = explode(':', $item, 2);
        } elseif (is_array($item)) {
            $chKey = (string) ($item['channel_key'] ?? '');
            $platform = (string) ($item['platform'] ?? '');
        }
        $chKey = trim($chKey);
        $platform = strtolower(trim($platform));

        if (!isset($channelsByKey[$chKey])) {
            $errors[] = "未知的粉專代碼：{$chKey}";
            continue;
        }
        if (!in_array($platform, SOCIAL_SUPPORTED_PLATFORMS, true)) {
            $errors[] = "不支援的發布平台：{$platform}";
            continue;
        }
        $chCfg = $channelsByKey[$chKey];
        $enabledField = "{$platform}_enabled";
        if (empty($chCfg[$enabledField])) {
            $platLabels = [
                'fb' => 'Facebook',
                'ig' => 'Instagram',
                'threads' => 'Threads',
                'telegram' => 'Telegram',
                'discord' => 'Discord',
            ];
            $pLabel = $platLabels[$platform] ?? strtoupper($platform);
            if ($platform === 'ig') {
                $errors[] = "粉專「{$chCfg['name']}」未綁定 Instagram，不可送出 IG 目標。";
            } else {
                $errors[] = "粉專「{$chCfg['name']}」未啟用 {$pLabel} 發布。";
            }
            continue;
        }
        $pairKey = "{$chKey}:{$platform}";
        if (isset($seen[$pairKey])) {
            continue;
        }
        $seen[$pairKey] = true;
        $selectedPlatforms[$platform] = true;
        $targets[] = ['channel_key' => $chKey, 'platform' => $platform];
    }

    if (count($targets) === 0) {
        $errors[] = '請至少勾選一個粉專與發布平台。';
    }

    $composedText = social_compose_text_with_link($body, $linkUrl);
    $composedLen = mb_strlen($composedText, 'UTF-8');

    if (!empty($selectedPlatforms['ig'])) {
        if ($imageUrl === '' || $imageKey === '') {
            $errors[] = '已勾選 Instagram 平台，必須先上傳一張圖片（將自動轉存為 .jpg）。';
        }
        $effectiveIg = social_effective_ig_body($body, $igOverride);
        $effectiveLen = mb_strlen($effectiveIg, 'UTF-8');
        if ($effectiveLen > SOCIAL_IG_MAX_CHARS) {
            $errors[] = "IG 有效文案不可超過 2,200 字（目前 {$effectiveLen} 字），請精簡文案或填寫 IG 專用文案。";
        }
    }

    if (!empty($selectedPlatforms['threads'])) {
        if ($composedLen > SOCIAL_THREADS_MAX_CHARS) {
            $errors[] = "Threads 有效文案（含附加連結）不可超過 500 字（目前 {$composedLen} 字）。";
        }
        $distinctUrls = social_count_distinct_urls($composedText);
        if ($distinctUrls > SOCIAL_THREADS_MAX_URLS) {
            $errors[] = "Threads 貼文不重複連結不可超過 5 個（目前 {$distinctUrls} 個）。";
        }
    }

    if (!empty($selectedPlatforms['telegram'])) {
        if ($imageUrl !== '' && $composedLen > SOCIAL_TELEGRAM_CAPTION_MAX_CHARS) {
            $errors[] = "Telegram 附圖貼文圖說（含附加連結）不可超過 1,024 字（目前 {$composedLen} 字）。";
        } elseif ($imageUrl === '' && $composedLen > SOCIAL_TELEGRAM_TEXT_MAX_CHARS) {
            $errors[] = "Telegram 純文字貼文不可超過 4,096 字（目前 {$composedLen} 字）。";
        }
    }

    if (!empty($selectedPlatforms['discord'])) {
        if ($composedLen > SOCIAL_DISCORD_MAX_CHARS) {
            $errors[] = "Discord 貼文內容（含附加連結）不可超過 2,000 字（目前 {$composedLen} 字）。";
        }
    }

    if ($errors !== []) {
        throw new SocialValidationException($errors);
    }

    usort($targets, static fn(array $a, array $b): int => ($a['channel_key'] . ':' . $a['platform']) <=> ($b['channel_key'] . ':' . $b['platform']));

    return [
        'title' => $title,
        'body' => $body,
        'ig_body_override' => $igOverride,
        'link_url' => $linkUrl,
        'image_object_key' => $imageKey,
        'image_public_url' => $imageUrl,
        'is_routine' => $isRoutine,
        'routine_category' => $routineCategory,
        'scheduled_at' => (string) $scheduledAt,
        'targets' => $targets,
    ];
}

function social_write_audit_log(
    PDO $pdo,
    int $postId,
    string $actorEmail,
    string $actorRole,
    string $action,
    string $fromStatus,
    string $toStatus,
    string $note,
    string $createdAt
): void {
    $stmt = $pdo->prepare(
        'INSERT INTO social_audit_logs (post_id, actor_email, actor_role, action, from_status, to_status, note, created_at)
         VALUES (:post_id, :actor_email, :actor_role, :action, :from_status, :to_status, :note, :created_at)'
    );
    $stmt->execute([
        ':post_id' => $postId,
        ':actor_email' => $actorEmail,
        ':actor_role' => $actorRole,
        ':action' => $action,
        ':from_status' => $fromStatus,
        ':to_status' => $toStatus,
        ':note' => $note,
        ':created_at' => $createdAt,
    ]);
}

function social_count_image_references(PDO $pdo, string $objectKey, ?int $excludePostId = null): int
{
    if ($objectKey === '') {
        return 0;
    }
    if ($excludePostId !== null) {
        $stmt = $pdo->prepare("SELECT COUNT(*) FROM social_posts WHERE image_object_key = :k AND id != :id AND status != 'cancelled'");
        $stmt->execute([':k' => $objectKey, ':id' => $excludePostId]);
    } else {
        $stmt = $pdo->prepare("SELECT COUNT(*) FROM social_posts WHERE image_object_key = :k AND status != 'cancelled'");
        $stmt->execute([':k' => $objectKey]);
    }
    return (int) $stmt->fetchColumn();
}

function social_assert_no_dispatching_targets(PDO $pdo, int $postId): void
{
    $stmt = $pdo->prepare("SELECT COUNT(*) FROM social_post_targets WHERE post_id = :id AND target_status = 'dispatching'");
    $stmt->execute([':id' => $postId]);
    if ((int) $stmt->fetchColumn() > 0) {
        throw new SocialConflictException('貼文正在發布中，無法取消或修改。');
    }
}

/**
 * Enforce editor ownership/routine scope for scheduled/failed post management (spec Section 6).
 *
 * @param array<string, mixed> $user
 * @param array<string, mixed> $existing
 */
function social_assert_editor_scope(array $user, array $existing, string $actionDesc): void
{
    if (($user['role'] ?? '') === 'approver') {
        return;
    }
    $actorEmail = strtolower((string) ($user['email'] ?? ''));
    $isOwn = strtolower((string) ($existing['created_by'] ?? '')) === $actorEmail;
    $isRoutine = ((int) ($existing['is_routine'] ?? 0) === 1);
    if (!$isOwn && !$isRoutine) {
        throw new SocialAuthException("編輯僅可{$actionDesc}本人建立或例行貼文。");
    }
}

function social_post_was_rejected(PDO $pdo, int $postId): bool
{
    $stmt = $pdo->prepare("SELECT 1 FROM social_audit_logs WHERE post_id = :id AND action = 'reject' LIMIT 1");
    $stmt->execute([':id' => $postId]);
    return $stmt->fetchColumn() !== false;
}

/**
 * @return array<string, mixed>|null
 */
function social_get_post(PDO $pdo, int $postId): ?array
{
    $stmt = $pdo->prepare('SELECT * FROM social_posts WHERE id = :id');
    $stmt->execute([':id' => $postId]);
    $post = $stmt->fetch();
    if ($post === false) {
        return null;
    }

    $tStmt = $pdo->prepare('SELECT * FROM social_post_targets WHERE post_id = :id ORDER BY channel_key ASC, platform ASC');
    $tStmt->execute([':id' => $postId]);
    $targets = $tStmt->fetchAll();

    $aStmt = $pdo->prepare('SELECT * FROM social_audit_logs WHERE post_id = :id ORDER BY id DESC LIMIT 30');
    $aStmt->execute([':id' => $postId]);
    $audits = $aStmt->fetchAll();

    $post['id'] = (int) $post['id'];
    $post['is_routine'] = (int) $post['is_routine'];
    $post['was_rejected'] = social_post_was_rejected($pdo, $postId);
    $post['targets'] = $targets;
    $post['audit_logs'] = $audits;
    return $post;
}

/**
 * @param array<string, mixed> $filters
 * @return list<array<string, mixed>>
 */
function social_list_posts(PDO $pdo, array $filters = []): array
{
    $where = [];
    $params = [];

    if (!empty($filters['week_start']) && is_string($filters['week_start'])) {
        $where[] = 'substr(scheduled_at, 1, 10) >= :week_start';
        $params[':week_start'] = $filters['week_start'];
    }
    if (!empty($filters['week_end']) && is_string($filters['week_end'])) {
        $where[] = 'substr(scheduled_at, 1, 10) <= :week_end';
        $params[':week_end'] = $filters['week_end'];
    }
    if (!empty($filters['status']) && is_string($filters['status']) && $filters['status'] !== 'all') {
        $where[] = 'status = :status';
        $params[':status'] = $filters['status'];
    }
    if (!empty($filters['approval_type']) && is_string($filters['approval_type']) && $filters['approval_type'] !== 'all') {
        $where[] = 'approval_type = :approval_type';
        $params[':approval_type'] = $filters['approval_type'];
    }
    if (!empty($filters['routine_category']) && is_string($filters['routine_category']) && $filters['routine_category'] !== 'all') {
        $where[] = 'routine_category = :routine_category';
        $params[':routine_category'] = $filters['routine_category'];
    }
    if (!empty($filters['channel_key']) && is_string($filters['channel_key']) && $filters['channel_key'] !== 'all') {
        $where[] = 'EXISTS (SELECT 1 FROM social_post_targets t WHERE t.post_id = social_posts.id AND t.channel_key = :channel_key)';
        $params[':channel_key'] = $filters['channel_key'];
    }

    $sql = 'SELECT * FROM social_posts';
    if ($where !== []) {
        $sql .= ' WHERE ' . implode(' AND ', $where);
    }
    $sql .= ' ORDER BY scheduled_at ASC, id DESC';

    $stmt = $pdo->prepare($sql);
    $stmt->execute($params);
    $posts = $stmt->fetchAll();

    if ($posts === []) {
        return [];
    }

    $ids = array_map(static fn(array $p): int => (int) $p['id'], $posts);
    $placeholders = implode(',', array_fill(0, count($ids), '?'));
    $tStmt = $pdo->prepare("SELECT * FROM social_post_targets WHERE post_id IN ({$placeholders}) ORDER BY channel_key ASC, platform ASC");
    $tStmt->execute($ids);
    $targetsByPost = [];
    foreach ($tStmt->fetchAll() as $t) {
        $pid = (int) $t['post_id'];
        $targetsByPost[$pid][] = $t;
    }

    $rStmt = $pdo->prepare("SELECT DISTINCT post_id FROM social_audit_logs WHERE action = 'reject' AND post_id IN ({$placeholders})");
    $rStmt->execute($ids);
    $rejectedIds = [];
    foreach ($rStmt->fetchAll() as $r) {
        $rejectedIds[(int) $r['post_id']] = true;
    }

    foreach ($posts as &$p) {
        $pid = (int) $p['id'];
        $p['id'] = $pid;
        $p['is_routine'] = (int) $p['is_routine'];
        $p['was_rejected'] = isset($rejectedIds[$pid]);
        $p['targets'] = $targetsByPost[$pid] ?? [];
    }
    unset($p);

    return $posts;
}

/**
 * @param array<string, mixed> $filters
 * @return list<array<string, mixed>>
 */
function social_list_audit_logs(PDO $pdo, array $filters = []): array
{
    $where = [];
    $params = [];

    if (!empty($filters['approval_type']) && is_string($filters['approval_type']) && $filters['approval_type'] !== 'all') {
        $where[] = 'p.approval_type = :approval_type';
        $params[':approval_type'] = $filters['approval_type'];
    }
    if (!empty($filters['routine_category']) && is_string($filters['routine_category']) && $filters['routine_category'] !== 'all') {
        $where[] = 'p.routine_category = :routine_category';
        $params[':routine_category'] = $filters['routine_category'];
    }
    if (!empty($filters['post_id'])) {
        $where[] = 'a.post_id = :post_id';
        $params[':post_id'] = (int) $filters['post_id'];
    }
    if (!empty($filters['date_from']) && is_string($filters['date_from'])) {
        $where[] = 'substr(a.created_at, 1, 10) >= :date_from';
        $params[':date_from'] = $filters['date_from'];
    }
    if (!empty($filters['date_to']) && is_string($filters['date_to'])) {
        $where[] = 'substr(a.created_at, 1, 10) <= :date_to';
        $params[':date_to'] = $filters['date_to'];
    }

    $sql = 'SELECT a.*, p.title AS post_title, p.status AS post_status, p.approval_type, p.routine_category, p.scheduled_at
            FROM social_audit_logs a
            LEFT JOIN social_posts p ON p.id = a.post_id';
    if ($where !== []) {
        $sql .= ' WHERE ' . implode(' AND ', $where);
    }
    $sql .= ' ORDER BY a.id DESC LIMIT 200';

    $stmt = $pdo->prepare($sql);
    $stmt->execute($params);
    return $stmt->fetchAll();
}

/**
 * Create a new draft post.
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @param array<string, mixed> $payload
 * @return array{post: array<string, mixed>, notice: string, orphaned_image_key: string}
 */
function social_create_post(PDO $pdo, array $config, array $user, array $payload): array
{
    social_require_capability($user, 'write');
    $clean = social_validate_post_payload($payload, $config);
    $now = social_now_iso($config);
    $actorEmail = (string) $user['email'];
    $actorRole = in_array($user['role'], ['approver', 'editor'], true) ? (string) $user['role'] : 'editor';

    $postId = social_tx($pdo, static function () use ($pdo, $clean, $actorEmail, $actorRole, $now): int {
        $stmt = $pdo->prepare(
            'INSERT INTO social_posts (
                title, body, ig_body_override, link_url,
                image_object_key, image_public_url,
                is_routine, routine_category, status,
                scheduled_at, created_by, updated_by, created_at, updated_at
             ) VALUES (
                :title, :body, :ig_body_override, :link_url,
                :image_object_key, :image_public_url,
                :is_routine, :routine_category, :status,
                :scheduled_at, :created_by, :updated_by, :created_at, :updated_at
             )'
        );
        $stmt->execute([
            ':title' => $clean['title'],
            ':body' => $clean['body'],
            ':ig_body_override' => $clean['ig_body_override'],
            ':link_url' => $clean['link_url'],
            ':image_object_key' => $clean['image_object_key'],
            ':image_public_url' => $clean['image_public_url'],
            ':is_routine' => $clean['is_routine'],
            ':routine_category' => $clean['routine_category'],
            ':status' => 'draft',
            ':scheduled_at' => $clean['scheduled_at'],
            ':created_by' => $actorEmail,
            ':updated_by' => $actorEmail,
            ':created_at' => $now,
            ':updated_at' => $now,
        ]);
        $newId = (int) $pdo->lastInsertId();

        $tStmt = $pdo->prepare(
            'INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key)
             VALUES (:post_id, :channel_key, :platform, :target_status, :idempotency_key)'
        );
        foreach ($clean['targets'] as $t) {
            $tStmt->execute([
                ':post_id' => $newId,
                ':channel_key' => $t['channel_key'],
                ':platform' => $t['platform'],
                ':target_status' => 'pending',
                ':idempotency_key' => "post_{$newId}_{$t['channel_key']}_{$t['platform']}",
            ]);
        }

        social_write_audit_log($pdo, $newId, $actorEmail, $actorRole, 'create', '', 'draft', '建立草稿', $now);
        return $newId;
    });

    return [
        'post' => social_get_post($pdo, $postId) ?? [],
        'notice' => '草稿已儲存。',
        'orphaned_image_key' => '',
    ];
}

/**
 * Update an existing post with post-approval downgrade protection (`edit_after_approve`).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @param array<string, mixed> $payload
 * @return array{post: array<string, mixed>, notice: string, orphaned_image_key: string}
 */
function social_update_post(PDO $pdo, array $config, array $user, int $postId, array $payload): array
{
    social_require_capability($user, 'write');
    $expectedUpdatedAt = trim((string) ($payload['expected_updated_at'] ?? $payload['updated_at'] ?? ''));
    if ($expectedUpdatedAt === '') {
        throw new SocialConflictException('缺少貼文版本時間（expected_updated_at），請重新整理頁面後再儲存。');
    }
    $clean = social_validate_post_payload($payload, $config);
    $actorEmail = (string) $user['email'];
    $actorRole = in_array($user['role'], ['approver', 'editor'], true) ? (string) $user['role'] : 'editor';

    $txResult = social_tx($pdo, static function () use ($pdo, $config, $user, $postId, $clean, $actorEmail, $actorRole, $expectedUpdatedAt): array {
        $orphanedImageKey = '';
        $notice = '貼文已更新。';

        $existing = social_get_post($pdo, $postId);
        if ($existing === null) {
            throw new SocialNotFoundException("找不到貼文 #{$postId}。");
        }

        if ((string) $existing['updated_at'] !== $expectedUpdatedAt) {
            throw new SocialConflictException('這篇剛被別人改過，請重新整理後再編輯。');
        }

        $oldStatus = (string) $existing['status'];
        if (in_array($oldStatus, SOCIAL_LOCKED_EDIT_STATUSES, true)) {
            throw new SocialConflictException("貼文目前狀態為 {$oldStatus}，禁止修改內容或排程時間。");
        }
        social_assert_no_dispatching_targets($pdo, $postId);

        if ($oldStatus === 'scheduled') {
            social_assert_editor_scope($user, $existing, '修改已核可之');
        }

        $oldTargets = array_map(static fn(array $t): string => $t['channel_key'] . ':' . $t['platform'], $existing['targets']);
        sort($oldTargets);
        $newTargets = array_map(static fn(array $t): string => $t['channel_key'] . ':' . $t['platform'], $clean['targets']);
        sort($newTargets);

        $changedContentFields = [];
        foreach (['title', 'body', 'ig_body_override', 'link_url', 'image_object_key', 'image_public_url', 'is_routine', 'routine_category'] as $ck) {
            if ((string) $existing[$ck] !== (string) $clean[$ck]) {
                $changedContentFields[] = $ck;
            }
        }
        if ($oldTargets !== $newTargets) {
            $changedContentFields[] = 'targets';
        }
        $timeChanged = ((string) $existing['scheduled_at'] !== (string) $clean['scheduled_at']);

        $newStatus = $oldStatus;
        $approvedBy = (string) $existing['approved_by'];
        $approvedAt = (string) $existing['approved_at'];
        $approvalType = (string) $existing['approval_type'];
        $auditAction = 'edit';
        $auditNote = $changedContentFields !== []
            ? '異動欄位：' . implode(', ', $changedContentFields)
            : ($timeChanged ? "調整排程時間：{$existing['scheduled_at']} → {$clean['scheduled_at']}" : '儲存更新');

        if ($oldStatus === 'scheduled') {
            if ($changedContentFields !== []) {
                $newStatus = 'draft';
                $approvedBy = '';
                $approvedAt = '';
                $approvalType = '';
                $auditAction = 'edit_after_approve';
                $auditNote = '核可後改動內容強制退回草稿，異動欄位：' . implode(', ', $changedContentFields);
                $notice = '已修改核可貼文內容，狀態已強制退回「草稿」，須重新核可才會排程發布。';
            } elseif ($timeChanged) {
                social_assert_future_scheduled_at($clean['scheduled_at'], $config);
                $canDirectReschedule = ($actorRole === 'approver')
                    || ($actorRole === 'editor' && $approvalType === 'self_routine');
                if ($canDirectReschedule) {
                    $newStatus = 'scheduled';
                    $auditAction = 'reschedule';
                    $auditNote = "調整排程時間：{$existing['scheduled_at']} → {$clean['scheduled_at']}";
                    $notice = '已更新排程發布時間。';
                } else {
                    $newStatus = 'draft';
                    $approvedBy = '';
                    $approvedAt = '';
                    $approvalType = '';
                    $auditAction = 'edit_after_approve';
                    $auditNote = "編輯異動主管核可貼文時間（{$existing['scheduled_at']} → {$clean['scheduled_at']}），退回草稿重審";
                    $notice = '已變更主管核可貼文的排程時間，狀態已退回「草稿」須重新送審。';
                }
            }
        } elseif ($oldStatus === 'pending_approval') {
            $newStatus = 'draft';
            $auditAction = 'edit';
            $auditNote = '修改待核可貼文並退回草稿，異動欄位：' . ($changedContentFields !== [] ? implode(', ', $changedContentFields) : 'scheduled_at');
            $notice = '已更新貼文並轉回草稿，請重新送審。';
        }

        $now = social_next_updated_at($config, (string) $existing['updated_at']);

        $updSql = 'UPDATE social_posts SET
                title = :title,
                body = :body,
                ig_body_override = :ig_body_override,
                link_url = :link_url,
                image_object_key = :image_object_key,
                image_public_url = :image_public_url,
                is_routine = :is_routine,
                routine_category = :routine_category,
                status = :status,
                scheduled_at = :scheduled_at,
                updated_by = :updated_by,
                approved_by = :approved_by,
                approved_at = :approved_at,
                approval_type = :approval_type,
                updated_at = :updated_at
             WHERE id = :id AND updated_at = :expected_updated_at';
        $updParams = [
            ':title' => $clean['title'],
            ':body' => $clean['body'],
            ':ig_body_override' => $clean['ig_body_override'],
            ':link_url' => $clean['link_url'],
            ':image_object_key' => $clean['image_object_key'],
            ':image_public_url' => $clean['image_public_url'],
            ':is_routine' => $clean['is_routine'],
            ':routine_category' => $clean['routine_category'],
            ':status' => $newStatus,
            ':scheduled_at' => $clean['scheduled_at'],
            ':updated_by' => $actorEmail,
            ':approved_by' => $approvedBy,
            ':approved_at' => $approvedAt,
            ':approval_type' => $approvalType,
            ':updated_at' => $now,
            ':id' => $postId,
            ':expected_updated_at' => $expectedUpdatedAt,
        ];
        $updStmt = $pdo->prepare($updSql);
        $updStmt->execute($updParams);
        if ($updStmt->rowCount() === 0) {
            throw new SocialConflictException('這篇剛被別人改過，請重新整理後再編輯。');
        }

        if ($oldTargets !== $newTargets) {
            $pdo->prepare('DELETE FROM social_post_targets WHERE post_id = :id')->execute([':id' => $postId]);
            $insT = $pdo->prepare(
                'INSERT INTO social_post_targets (post_id, channel_key, platform, target_status, idempotency_key)
                 VALUES (:post_id, :channel_key, :platform, :target_status, :idempotency_key)'
            );
            foreach ($clean['targets'] as $t) {
                $insT->execute([
                    ':post_id' => $postId,
                    ':channel_key' => $t['channel_key'],
                    ':platform' => $t['platform'],
                    ':target_status' => 'pending',
                    ':idempotency_key' => "post_{$postId}_{$t['channel_key']}_{$t['platform']}",
                ]);
            }
        }

        $oldImageKey = (string) $existing['image_object_key'];
        if ($oldImageKey !== '' && $oldImageKey !== $clean['image_object_key']) {
            if (social_count_image_references($pdo, $oldImageKey, $postId) === 0) {
                $orphanedImageKey = $oldImageKey;
            }
        }

        social_write_audit_log($pdo, $postId, $actorEmail, $actorRole, $auditAction, $oldStatus, $newStatus, $auditNote, $now);
        return [
            'notice' => $notice,
            'orphaned_image_key' => $orphanedImageKey,
        ];
    });

    return [
        'post' => social_get_post($pdo, $postId) ?? [],
        'notice' => $txResult['notice'],
        'orphaned_image_key' => $txResult['orphaned_image_key'],
    ];
}

/**
 * Require a non-empty optimistic-lock timestamp (`expected_updated_at`).
 */
function social_require_expected_updated_at(string $expectedUpdatedAt): string
{
    $clean = trim($expectedUpdatedAt);
    if ($clean === '') {
        throw new SocialConflictException('缺少貼文版本時間（expected_updated_at），請重新整理頁面後再操作。');
    }
    return $clean;
}

/**
 * Submit a draft post for approver review (`draft` -> `pending_approval`).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @return array{post: array<string, mixed>, notice: string}
 */
function social_submit_post(PDO $pdo, array $config, array $user, int $postId): array
{
    social_require_capability($user, 'write');
    $actorEmail = (string) $user['email'];
    $actorRole = in_array($user['role'], ['approver', 'editor'], true) ? (string) $user['role'] : 'editor';

    social_tx($pdo, static function () use ($pdo, $config, $postId, $actorEmail, $actorRole): void {
        $existing = social_get_post($pdo, $postId);
        if ($existing === null) {
            throw new SocialNotFoundException("找不到貼文 #{$postId}。");
        }
        if ($existing['status'] !== 'draft') {
            throw new SocialConflictException("僅「草稿」狀態可送交核可（目前狀態：{$existing['status']}）。");
        }

        $now = social_next_updated_at($config, (string) $existing['updated_at']);
        $pdo->prepare(
            "UPDATE social_posts
             SET status = 'pending_approval',
                 submitted_at = :now,
                 rejected_reason = '',
                 updated_by = :actor,
                 updated_at = :now
             WHERE id = :id"
        )->execute([':now' => $now, ':actor' => $actorEmail, ':id' => $postId]);

        social_write_audit_log($pdo, $postId, $actorEmail, $actorRole, 'submit', 'draft', 'pending_approval', '送交主管核可', $now);
    });

    return [
        'post' => social_get_post($pdo, $postId) ?? [],
        'notice' => '已送交核可，等待主管審核。',
    ];
}

/**
 * Approve a post (`draft` or `pending_approval` -> `scheduled`).
 * - Approver can approve any `draft` or `pending_approval` post (`approval_type = 'approver'`, action `approve_approver`).
 * - Editor can ONLY self-approve routine (`is_routine = 1`) posts in `draft` when `allow_editor_routine_self_approve = true`
 *   (`approval_type = 'self_routine'`, action `approve_self`). Non-routine posts by editors are strictly denied (403).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @return array{post: array<string, mixed>, notice: string}
 */
function social_approve_post(PDO $pdo, array $config, array $user, int $postId, string $expectedUpdatedAt): array
{
    social_require_capability($user, 'write');
    $actorEmail = (string) $user['email'];
    $actorRole = (string) $user['role'];

    $notice = social_tx($pdo, static function () use ($pdo, $config, $user, $postId, $expectedUpdatedAt, $actorEmail, $actorRole): string {
        $existing = social_get_post($pdo, $postId);
        if ($existing === null) {
            throw new SocialNotFoundException("找不到貼文 #{$postId}。");
        }

        // 檢查順序：權限 → 狀態 → 版本（避免無權限的編輯因缺版本拿到 409 而非 403）
        $isRoutine = ((int) $existing['is_routine'] === 1);
        if ($actorRole === 'approver') {
            $approvalType = 'approver';
            $auditAction = 'approve_approver';
            $auditNote = $isRoutine ? '主管直接核可例行貼文並排程' : '主管核可非例行貼文並排程';
            $notice = '已核可並加入排程。';
        } else {
            if (!$isRoutine) {
                throw new SocialAuthException('非例行貼文須由主管核可人審核，編輯不可自行核可。');
            }
            if (empty($user['can_self_approve_routine'])) {
                throw new SocialAuthException('系統目前未開放編輯自核例行貼文，請送交主管核可。');
            }
            // 依熊哥 2026-12-25 決議：曾被退回過的貼文（依不可篡改稽核紀錄判斷，不依會被清空的 rejected_reason），
            // 即使編輯改為例行貼文，仍不得自核，須由主管核可
            if (social_post_was_rejected($pdo, $postId)) {
                throw new SocialAuthException('此篇曾被退回，須由主管核可。');
            }
            $approvalType = 'self_routine';
            $auditAction = 'approve_self';
            $catLabel = $config['roles']['routine_categories_by_key'][$existing['routine_category']] ?? $existing['routine_category'];
            $auditNote = "編輯例行自核（類別：{$catLabel}）";
            $notice = '例行貼文已自核並加入排程。';
        }

        $oldStatus = (string) $existing['status'];
        if (!in_array($oldStatus, ['draft', 'pending_approval'], true)) {
            throw new SocialConflictException("貼文目前狀態為 {$oldStatus}，無法核可。");
        }
        if ($actorRole !== 'approver' && $oldStatus !== 'draft') {
            throw new SocialConflictException('編輯僅可於草稿狀態自核例行貼文。');
        }

        $expected = social_require_expected_updated_at($expectedUpdatedAt);
        if ((string) $existing['updated_at'] !== $expected) {
            throw new SocialConflictException('內容已變更，請重新整理後再審。');
        }

        // 核可前再檢查一次預定發布時間，避免改內容退草稿或新建過去時間貼文送審核可後立即誤發
        social_assert_future_scheduled_at(
            (string) $existing['scheduled_at'],
            $config,
            null,
            '時間已過，請改成未來的時間再核可。'
        );

        $now = social_next_updated_at($config, (string) $existing['updated_at']);
        $upd = $pdo->prepare(
            "UPDATE social_posts
             SET status = 'scheduled',
                 approved_by = :actor,
                 approved_at = :now,
                 approval_type = :approval_type,
                 rejected_reason = '',
                 updated_by = :actor,
                 updated_at = :now
             WHERE id = :id AND updated_at = :expected_updated_at"
        );
        $upd->execute([
            ':actor' => $actorEmail,
            ':now' => $now,
            ':approval_type' => $approvalType,
            ':id' => $postId,
            ':expected_updated_at' => $expected,
        ]);
        if ($upd->rowCount() === 0) {
            throw new SocialConflictException('內容已變更，請重新整理後再審。');
        }

        social_write_audit_log($pdo, $postId, $actorEmail, $actorRole, $auditAction, $oldStatus, 'scheduled', $auditNote, $now);
        return $notice;
    });

    return [
        'post' => social_get_post($pdo, $postId) ?? [],
        'notice' => $notice,
    ];
}

/**
 * Reject a pending_approval post back to `draft` (approver only; non-empty reason required; image preserved).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @return array{post: array<string, mixed>, notice: string}
 */
function social_reject_post(PDO $pdo, array $config, array $user, int $postId, string $reason, string $expectedUpdatedAt): array
{
    social_require_capability($user, 'approve_nonroutine');
    $cleanReason = trim($reason);
    if ($cleanReason === '') {
        throw new SocialValidationException(['退回貼文時必須填寫退回原因。']);
    }
    if (mb_strlen($cleanReason, 'UTF-8') > 500) {
        throw new SocialValidationException(['退回原因不可超過 500 字。']);
    }
    $expected = social_require_expected_updated_at($expectedUpdatedAt);

    $actorEmail = (string) $user['email'];

    social_tx($pdo, static function () use ($pdo, $config, $postId, $expected, $actorEmail, $cleanReason): void {
        $existing = social_get_post($pdo, $postId);
        if ($existing === null) {
            throw new SocialNotFoundException("找不到貼文 #{$postId}。");
        }
        if ((string) $existing['updated_at'] !== $expected) {
            throw new SocialConflictException('內容已變更，請重新整理後再審。');
        }
        if ($existing['status'] !== 'pending_approval') {
            throw new SocialConflictException("僅「待核可」狀態可退回（目前狀態：{$existing['status']}）。");
        }

        $now = social_next_updated_at($config, (string) $existing['updated_at']);
        // Preserve image_object_key & image_public_url so editor can tweak copy without re-uploading
        $upd = $pdo->prepare(
            "UPDATE social_posts
             SET status = 'draft',
                 rejected_reason = :reason,
                 approved_by = '',
                 approved_at = '',
                 approval_type = '',
                 updated_by = :actor,
                 updated_at = :now
             WHERE id = :id AND updated_at = :expected_updated_at"
        );
        $upd->execute([
            ':reason' => $cleanReason,
            ':actor' => $actorEmail,
            ':now' => $now,
            ':id' => $postId,
            ':expected_updated_at' => $expected,
        ]);
        if ($upd->rowCount() === 0) {
            throw new SocialConflictException('內容已變更，請重新整理後再審。');
        }

        social_write_audit_log($pdo, $postId, $actorEmail, 'approver', 'reject', 'pending_approval', 'draft', "退回原因：{$cleanReason}", $now);
    });

    return [
        'post' => social_get_post($pdo, $postId) ?? [],
        'notice' => '已退回草稿並保留原圖片。',
    ];
}

/**
 * Reschedule a `scheduled` post's publish time (respecting dispatching mutex & role rules).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @return array{post: array<string, mixed>, notice: string}
 */
function social_reschedule_post(PDO $pdo, array $config, array $user, int $postId, string $newScheduledAtInput, string $expectedUpdatedAt): array
{
    social_require_capability($user, 'write');
    $expected = social_require_expected_updated_at($expectedUpdatedAt);
    $newIso = social_parse_scheduled_at($newScheduledAtInput, $config);
    if ($newIso === null) {
        throw new SocialValidationException(['請提供有效的預定發布日期與時間。']);
    }
    social_assert_future_scheduled_at($newIso, $config);

    $actorEmail = (string) $user['email'];
    $actorRole = in_array($user['role'], ['approver', 'editor'], true) ? (string) $user['role'] : 'editor';

    $notice = social_tx($pdo, static function () use ($pdo, $config, $user, $postId, $expected, $newIso, $actorEmail, $actorRole): string {
        $existing = social_get_post($pdo, $postId);
        if ($existing === null) {
            throw new SocialNotFoundException("找不到貼文 #{$postId}。");
        }
        if ((string) $existing['updated_at'] !== $expected) {
            throw new SocialConflictException('內容已變更，請重新整理後再操作。');
        }
        if ($existing['status'] !== 'scheduled') {
            throw new SocialConflictException("僅「已核可排程」狀態可調整排程時間（目前狀態：{$existing['status']}）。");
        }
        social_assert_no_dispatching_targets($pdo, $postId);
        social_assert_editor_scope($user, $existing, '調整排程時間之');

        $oldIso = (string) $existing['scheduled_at'];
        $canDirect = ($actorRole === 'approver') || ($actorRole === 'editor' && $existing['approval_type'] === 'self_routine');
        $now = social_next_updated_at($config, (string) $existing['updated_at']);

        if ($canDirect) {
            $upd = $pdo->prepare(
                'UPDATE social_posts SET scheduled_at = :sched, updated_by = :actor, updated_at = :now WHERE id = :id AND updated_at = :expected_updated_at'
            );
            $upd->execute([':sched' => $newIso, ':actor' => $actorEmail, ':now' => $now, ':id' => $postId, ':expected_updated_at' => $expected]);
            if ($upd->rowCount() === 0) {
                throw new SocialConflictException('內容已變更，請重新整理後再操作。');
            }
            social_write_audit_log($pdo, $postId, $actorEmail, $actorRole, 'reschedule', 'scheduled', 'scheduled', "調整排程時間：{$oldIso} → {$newIso}", $now);
            return '已更新排程時間。';
        }

        $upd = $pdo->prepare(
            "UPDATE social_posts
             SET scheduled_at = :sched,
                 status = 'draft',
                 approved_by = '',
                 approved_at = '',
                 approval_type = '',
                 updated_by = :actor,
                 updated_at = :now
             WHERE id = :id AND updated_at = :expected_updated_at"
        );
        $upd->execute([':sched' => $newIso, ':actor' => $actorEmail, ':now' => $now, ':id' => $postId, ':expected_updated_at' => $expected]);
        if ($upd->rowCount() === 0) {
            throw new SocialConflictException('內容已變更，請重新整理後再操作。');
        }
        social_write_audit_log($pdo, $postId, $actorEmail, $actorRole, 'edit_after_approve', 'scheduled', 'draft', "編輯改動主管核可貼文時間（{$oldIso} → {$newIso}），退回草稿重審", $now);
        return '此貼文由主管核可，調整時間後已退回草稿，須重新送審。';
    });

    return [
        'post' => social_get_post($pdo, $postId) ?? [],
        'notice' => $notice,
    ];
}

/**
 * Cancel a post prior to publish (`draft`/`pending_approval`/`scheduled` -> `cancelled`),
 * guarding against `dispatching` targets and flagging unreferenced image for cleanup.
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @return array{post: array<string, mixed>, notice: string, orphaned_image_key: string}
 */
function social_cancel_post(PDO $pdo, array $config, array $user, int $postId, string $note = '', string $expectedUpdatedAt = ''): array
{
    social_require_capability($user, 'write');
    $expected = social_require_expected_updated_at($expectedUpdatedAt);
    $actorEmail = (string) $user['email'];
    $actorRole = in_array($user['role'], ['approver', 'editor'], true) ? (string) $user['role'] : 'editor';

    $orphanedImageKey = social_tx($pdo, static function () use ($pdo, $config, $user, $postId, $expected, $note, $actorEmail, $actorRole): string {
        $existing = social_get_post($pdo, $postId);
        if ($existing === null) {
            throw new SocialNotFoundException("找不到貼文 #{$postId}。");
        }
        if ((string) $existing['updated_at'] !== $expected) {
            throw new SocialConflictException('內容已變更，請重新整理後再操作。');
        }
        $oldStatus = (string) $existing['status'];
        if (!in_array($oldStatus, ['draft', 'pending_approval', 'scheduled'], true)) {
            throw new SocialConflictException("貼文目前狀態為 {$oldStatus}，無法取消排程。");
        }
        social_assert_no_dispatching_targets($pdo, $postId);
        social_assert_editor_scope($user, $existing, '取消');

        $now = social_next_updated_at($config, (string) $existing['updated_at']);
        $upd = $pdo->prepare(
            "UPDATE social_posts SET status = 'cancelled', updated_by = :actor, updated_at = :now WHERE id = :id AND updated_at = :expected_updated_at"
        );
        $upd->execute([':actor' => $actorEmail, ':now' => $now, ':id' => $postId, ':expected_updated_at' => $expected]);
        if ($upd->rowCount() === 0) {
            throw new SocialConflictException('內容已變更，請重新整理後再操作。');
        }

        $pdo->prepare(
            "UPDATE social_post_targets SET target_status = 'cancelled' WHERE post_id = :id AND target_status = 'pending'"
        )->execute([':id' => $postId]);

        $orphaned = '';
        $imgKey = (string) $existing['image_object_key'];
        if ($imgKey !== '' && social_count_image_references($pdo, $imgKey, $postId) === 0) {
            $orphaned = $imgKey;
        }

        $cleanNote = trim($note) !== '' ? '取消原因：' . trim($note) : '取消貼文排程';
        social_write_audit_log($pdo, $postId, $actorEmail, $actorRole, 'cancel', $oldStatus, 'cancelled', $cleanNote, $now);
        return $orphaned;
    });

    return [
        'post' => social_get_post($pdo, $postId) ?? [],
        'notice' => '已取消排程。',
        'orphaned_image_key' => $orphanedImageKey,
    ];
}

/**
 * Retry ONLY `failed` targets on a `partial_failed` / `failed` post (never resets `published` targets!).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @return array{post: array<string, mixed>, notice: string, retried_count: int}
 */
function social_retry_post(PDO $pdo, array $config, array $user, int $postId, string $expectedUpdatedAt): array
{
    social_require_capability($user, 'write');
    $expected = social_require_expected_updated_at($expectedUpdatedAt);
    $actorEmail = (string) $user['email'];
    $actorRole = in_array($user['role'], ['approver', 'editor'], true) ? (string) $user['role'] : 'editor';

    $retried = social_tx($pdo, static function () use ($pdo, $config, $user, $postId, $expected, $actorEmail, $actorRole): int {
        $existing = social_get_post($pdo, $postId);
        if ($existing === null) {
            throw new SocialNotFoundException("找不到貼文 #{$postId}。");
        }
        if ((string) $existing['updated_at'] !== $expected) {
            throw new SocialConflictException('內容已變更，請重新整理後再操作。');
        }
        $oldStatus = (string) $existing['status'];
        if (!in_array($oldStatus, ['partial_failed', 'failed'], true)) {
            throw new SocialConflictException("僅失敗或部分失敗的貼文可重新排程重試（目前狀態：{$oldStatus}）。");
        }
        social_assert_no_dispatching_targets($pdo, $postId);
        social_assert_editor_scope($user, $existing, '重試');

        // Reset ONLY `failed` targets without a recorded `remote_post_id` to `pending`;
        // `published` targets and targets that already succeeded remotely MUST NOT be re-sent.
        $updT = $pdo->prepare(
            "UPDATE social_post_targets
             SET target_status = 'pending',
                 attempt_count = 0,
                 error_code = '',
                 error_message = ''
             WHERE post_id = :id
               AND target_status = 'failed'
               AND TRIM(COALESCE(remote_post_id, '')) = ''"
        );
        $updT->execute([':id' => $postId]);
        $count = $updT->rowCount();
        if ($count === 0) {
            $chkSent = $pdo->prepare(
                "SELECT COUNT(*) FROM social_post_targets
                 WHERE post_id = :id
                   AND target_status = 'failed'
                   AND TRIM(COALESCE(remote_post_id, '')) <> ''"
            );
            $chkSent->execute([':id' => $postId]);
            if ((int) $chkSent->fetchColumn() > 0) {
                throw new SocialConflictException('失敗目標皆已記錄遠端貼文編號（remote_post_id），代表遠端可能已發出，禁止重試以免重複發文。');
            }
            throw new SocialConflictException('找不到可重試的失敗目標。');
        }

        $now = social_next_updated_at($config, (string) $existing['updated_at']);
        $upd = $pdo->prepare(
            "UPDATE social_posts SET status = 'scheduled', updated_by = :actor, updated_at = :now WHERE id = :id AND updated_at = :expected_updated_at"
        );
        $upd->execute([':actor' => $actorEmail, ':now' => $now, ':id' => $postId, ':expected_updated_at' => $expected]);
        if ($upd->rowCount() === 0) {
            throw new SocialConflictException('內容已變更，請重新整理後再操作。');
        }

        social_write_audit_log($pdo, $postId, $actorEmail, $actorRole, 'retry', $oldStatus, 'scheduled', "人工重試 {$count} 個失敗目標（已發布目標不重發）", $now);
        return $count;
    });

    return [
        'post' => social_get_post($pdo, $postId) ?? [],
        'notice' => "已將 {$retried} 個失敗目標重新排入發布佇列。",
        'retried_count' => $retried,
    ];
}
