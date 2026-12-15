<?php
declare(strict_types=1);

/**
 * SQLite WAL store, post validation, state transitions, and immutable audit log writer.
 *
 * Implements W2 core CRUD, paragraph normalization, IG 2,200-char & image guardrails,
 * channel/platform enforcement, post-approval edit downgrade (`edit_after_approve`),
 * image orphan reference counting, and weekly/list calendar queries.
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
const SOCIAL_IG_MAX_CHARS = 2200;
const SOCIAL_TITLE_MAX_CHARS = 60;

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
    }

    return $pdo;
}

/**
 * Normalize post body while preserving paragraph blank lines (`\n\n`).
 */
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
 * Parse and normalize a scheduled_at string to ISO 8601 with configured timezone.
 *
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
 * Compute effective Unicode character count for IG copy.
 */
function social_effective_ig_body(string $body, string $igOverride): string
{
    return $igOverride !== '' ? $igOverride : $body;
}

/**
 * Check whether an image URL is a valid `.jpg` reference for FB/IG publishing or local test preview.
 */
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
 * Validate and normalize incoming post payload against W1/W2 guardrails and `channels.json` / `roles.json`.
 *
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

    // Parse targets: accept list of "channel:platform" strings or [["channel_key" => ..., "platform" => ...]]
    $rawTargets = $payload['targets'] ?? [];
    if (!is_array($rawTargets)) {
        $rawTargets = [];
    }
    $channelsByKey = $config['channels_by_key'] ?? [];
    $targets = [];
    $seen = [];
    $hasIg = false;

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
        if (!in_array($platform, ['fb', 'ig'], true)) {
            $errors[] = "不支援的發布平台：{$platform}";
            continue;
        }
        $chCfg = $channelsByKey[$chKey];
        if ($platform === 'fb' && empty($chCfg['fb_enabled'])) {
            $errors[] = "粉專「{$chCfg['name']}」未啟用 Facebook 發布。";
            continue;
        }
        if ($platform === 'ig' && empty($chCfg['ig_enabled'])) {
            $errors[] = "粉專「{$chCfg['name']}」未綁定 Instagram，不可送出 IG 目標。";
            continue;
        }
        $pairKey = "{$chKey}:{$platform}";
        if (isset($seen[$pairKey])) {
            continue;
        }
        $seen[$pairKey] = true;
        if ($platform === 'ig') {
            $hasIg = true;
        }
        $targets[] = ['channel_key' => $chKey, 'platform' => $platform];
    }

    if (count($targets) === 0) {
        $errors[] = '請至少勾選一個粉專與發布平台。';
    }

    if ($hasIg) {
        if ($imageUrl === '' || $imageKey === '') {
            $errors[] = '已勾選 Instagram 平台，必須先上傳一張圖片（將自動轉存為 .jpg）。';
        }
        $effectiveIg = social_effective_ig_body($body, $igOverride);
        $effectiveLen = mb_strlen($effectiveIg, 'UTF-8');
        if ($effectiveLen > SOCIAL_IG_MAX_CHARS) {
            $errors[] = "IG 有效文案不可超過 2,200 字（目前 {$effectiveLen} 字），請精簡文案或填寫 IG 專用文案。";
        }
    }

    if ($errors !== []) {
        throw new SocialValidationException($errors);
    }

    // Sort targets deterministically for clean comparison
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

/**
 * Append a row to the immutable `social_audit_logs` table.
 */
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

/**
 * Count how many posts currently reference a given `image_object_key`.
 */
function social_count_image_references(PDO $pdo, string $objectKey, ?int $excludePostId = null): int
{
    if ($objectKey === '') {
        return 0;
    }
    if ($excludePostId !== null) {
        $stmt = $pdo->prepare('SELECT COUNT(*) FROM social_posts WHERE image_object_key = :k AND id != :id');
        $stmt->execute([':k' => $objectKey, ':id' => $excludePostId]);
    } else {
        $stmt = $pdo->prepare('SELECT COUNT(*) FROM social_posts WHERE image_object_key = :k');
        $stmt->execute([':k' => $objectKey]);
    }
    return (int) $stmt->fetchColumn();
}

/**
 * Fetch a single post with its targets and audit trail.
 *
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
    $post['targets'] = $targets;
    $post['audit_logs'] = $audits;
    return $post;
}

/**
 * List posts for weekly calendar, full list view, or approval/audit screens.
 *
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

    foreach ($posts as &$p) {
        $pid = (int) $p['id'];
        $p['id'] = $pid;
        $p['is_routine'] = (int) $p['is_routine'];
        $p['targets'] = $targetsByPost[$pid] ?? [];
    }
    unset($p);

    return $posts;
}

/**
 * Query recent immutable audit logs joined with post metadata (supports `approval_type=self_routine` & category filter).
 *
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

    $sql = 'SELECT a.*, p.title AS post_title, p.status AS post_status, p.approval_type, p.routine_category, p.scheduled_at
            FROM social_audit_logs a
            LEFT JOIN social_posts p ON p.id = a.post_id';
    if ($where !== []) {
        $sql .= ' WHERE ' . implode(' AND ', $where);
    }
    $sql .= ' ORDER BY a.id DESC LIMIT 100';

    $stmt = $pdo->prepare($sql);
    $stmt->execute($params);
    return $stmt->fetchAll();
}

/**
 * Create a new draft post in a `BEGIN IMMEDIATE` transaction.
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

    $post = social_get_post($pdo, $postId);
    return [
        'post' => $post ?? [],
        'notice' => '草稿已儲存。',
        'orphaned_image_key' => '',
    ];
}

/**
 * Update an existing post in a `BEGIN IMMEDIATE` transaction with post-approval downgrade guardrails.
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @param array<string, mixed> $payload
 * @return array{post: array<string, mixed>, notice: string, orphaned_image_key: string}
 */
function social_update_post(PDO $pdo, array $config, array $user, int $postId, array $payload): array
{
    social_require_capability($user, 'write');
    $clean = social_validate_post_payload($payload, $config);
    $now = social_now_iso($config);
    $actorEmail = (string) $user['email'];
    $actorRole = in_array($user['role'], ['approver', 'editor'], true) ? (string) $user['role'] : 'editor';

    $expectedUpdatedAt = trim((string) ($payload['expected_updated_at'] ?? $payload['updated_at'] ?? ''));

    $txResult = social_tx($pdo, static function () use ($pdo, $config, $postId, $clean, $actorEmail, $actorRole, $expectedUpdatedAt): array {
        $orphanedImageKey = '';
        $notice = '貼文已更新。';

        $existing = social_get_post($pdo, $postId);
        if ($existing === null) {
            throw new SocialNotFoundException("找不到貼文 #{$postId}。");
        }

        if ($expectedUpdatedAt !== '' && (string) $existing['updated_at'] !== $expectedUpdatedAt) {
            throw new SocialConflictException('這篇剛被別人改過，請重新整理後再編輯。');
        }

        $oldStatus = (string) $existing['status'];
        if (in_array($oldStatus, SOCIAL_LOCKED_EDIT_STATUSES, true)) {
            throw new SocialConflictException("貼文目前狀態為 {$oldStatus}，禁止修改內容或排程時間。");
        }

        // Guard: verify no target is currently dispatching
        $dispStmt = $pdo->prepare("SELECT COUNT(*) FROM social_post_targets WHERE post_id = :id AND target_status = 'dispatching'");
        $dispStmt->execute([':id' => $postId]);
        if ((int) $dispStmt->fetchColumn() > 0) {
            throw new SocialConflictException('貼文正在發布中，無法修改或取消。');
        }

        // Editor scope check for modifying already approved posts (spec Section 6)
        if ($oldStatus === 'scheduled' && $actorRole === 'editor') {
            $isOwn = (strtolower((string) $existing['created_by']) === $actorEmail);
            $isRoutineOld = ((int) $existing['is_routine'] === 1);
            if (!$isOwn && !$isRoutineOld) {
                throw new SocialAuthException('編輯僅可修改本人建立或例行類型的已核可貼文。');
            }
        }

        $oldTargets = array_map(
            static fn(array $t): string => $t['channel_key'] . ':' . $t['platform'],
            $existing['targets']
        );
        sort($oldTargets);
        $newTargets = array_map(
            static fn(array $t): string => $t['channel_key'] . ':' . $t['platform'],
            $clean['targets']
        );
        sort($newTargets);

        $changedContentFields = [];
        $contentKeys = [
            'title', 'body', 'ig_body_override', 'link_url',
            'image_object_key', 'image_public_url', 'is_routine', 'routine_category',
        ];
        foreach ($contentKeys as $ck) {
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
                // Mandatory downgrade to draft on any content modification
                $newStatus = 'draft';
                $approvedBy = '';
                $approvedAt = '';
                $approvalType = '';
                $auditAction = 'edit_after_approve';
                $auditNote = '核可後改動內容強制退回草稿，異動欄位：' . implode(', ', $changedContentFields);
                $notice = '已修改核可貼文內容，狀態已強制退回「草稿」，須重新核可才會排程發布。';
            } elseif ($timeChanged) {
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
             WHERE id = :id';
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
        ];
        if ($expectedUpdatedAt !== '') {
            $updSql .= ' AND updated_at = :expected_updated_at';
            $updParams[':expected_updated_at'] = $expectedUpdatedAt;
        }
        $updStmt = $pdo->prepare($updSql);
        $updStmt->execute($updParams);
        if ($updStmt->rowCount() === 0) {
            throw new SocialConflictException('這篇剛被別人改過，請重新整理後再編輯。');
        }

        if ($oldTargets !== $newTargets) {
            $delT = $pdo->prepare('DELETE FROM social_post_targets WHERE post_id = :id');
            $delT->execute([':id' => $postId]);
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

        // Check if old image was replaced/removed and is now unreferenced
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

    $post = social_get_post($pdo, $postId);
    return [
        'post' => $post ?? [],
        'notice' => $txResult['notice'],
        'orphaned_image_key' => $txResult['orphaned_image_key'],
    ];
}
