<?php
declare(strict_types=1);

/**
 * Same-origin JSON API for Social Scheduler (W2 + W3 + Warroom Overview).
 *
 * Enforces SSO Email header identity, RBAC (service_token & viewer denied writes/approvals),
 * Same-Origin Origin/Referer check, and CSRF token verification on all POST endpoints.
 */

require_once dirname(__DIR__) . '/lib/config.php';
require_once dirname(__DIR__) . '/lib/html.php';
require_once dirname(__DIR__) . '/lib/auth.php';
require_once dirname(__DIR__) . '/lib/media.php';
require_once dirname(__DIR__) . '/lib/store.php';
require_once dirname(__DIR__) . '/lib/notifier.php';
require_once dirname(__DIR__) . '/lib/warroom.php';

/**
 * @param array<string, mixed> $config
 * @param array<string, mixed> $server
 * @param array<string, mixed> $get
 * @param array<string, mixed> $post
 * @param array<string, mixed> $files
 * @return array{status: int, body: array<string, mixed>}
 */
function social_handle_api_request(
    array $config,
    PDO $pdo,
    array $server,
    array $get,
    array $post,
    array $files,
    ?string $rawBody = null
): array {
    $method = strtoupper((string) ($server['REQUEST_METHOD'] ?? 'GET'));
    $action = trim((string) ($get['action'] ?? $post['action'] ?? ''));

    try {
        $user = social_resolve_user($config, $server);
        social_require_capability($user, 'view');

        if ($method === 'POST') {
            if (!social_verify_same_origin($config, $server)) {
                throw new SocialAuthException('跨來源請求遭到拒絕（Origin／Referer 驗證未通過）。');
            }
            $csrf = trim((string) ($server['HTTP_X_CSRF_TOKEN'] ?? $post['csrf_token'] ?? ''));
            if (!social_verify_csrf_token($csrf)) {
                throw new SocialAuthException('CSRF 驗證未通過，請重新整理頁面後再試。');
            }
            social_require_capability($user, 'write');
        } elseif ($method !== 'GET') {
            return ['status' => 405, 'body' => ['ok' => false, 'error' => 'Method not allowed']];
        }

        if ($method === 'GET') {
            return match ($action) {
                'bootstrap' => [
                    'status' => 200,
                    'body' => [
                        'ok' => true,
                        'user' => [
                            'email' => $user['email'],
                            'role' => $user['role'],
                            'display_role' => $user['display_role'],
                            'can_write' => $user['can_write'],
                            'can_self_approve_routine' => $user['can_self_approve_routine'],
                            'can_approve_nonroutine' => $user['can_approve_nonroutine'],
                        ],
                        'posts' => social_list_posts($pdo),
                        'audit_logs' => social_list_audit_logs($pdo),
                        'warroom' => social_warroom_load($config, $pdo),
                    ],
                ],
                'warroom' => [
                    'status' => 200,
                    'body' => [
                        'ok' => true,
                        'warroom' => social_warroom_load($config, $pdo),
                    ],
                ],
                'posts' => [
                    'status' => 200,
                    'body' => [
                        'ok' => true,
                        'posts' => social_list_posts($pdo, [
                            'week_start' => isset($get['week_start']) ? (string) $get['week_start'] : '',
                            'week_end' => isset($get['week_end']) ? (string) $get['week_end'] : '',
                            'status' => isset($get['status']) ? (string) $get['status'] : '',
                            'channel_key' => isset($get['channel_key']) ? (string) $get['channel_key'] : '',
                            'approval_type' => isset($get['approval_type']) ? (string) $get['approval_type'] : '',
                            'routine_category' => isset($get['routine_category']) ? (string) $get['routine_category'] : '',
                        ]),
                    ],
                ],
                'post' => (static function () use ($pdo, $get): array {
                    $id = (int) ($get['id'] ?? 0);
                    if ($id <= 0) {
                        throw new SocialValidationException(['請提供有效的貼文編號。']);
                    }
                    $p = social_get_post($pdo, $id);
                    if ($p === null) {
                        throw new SocialNotFoundException("找不到貼文 #{$id}。");
                    }
                    return ['status' => 200, 'body' => ['ok' => true, 'post' => $p]];
                })(),
                'audit_logs' => [
                    'status' => 200,
                    'body' => [
                        'ok' => true,
                        'audit_logs' => social_list_audit_logs($pdo, [
                            'approval_type' => isset($get['approval_type']) ? (string) $get['approval_type'] : '',
                            'routine_category' => isset($get['routine_category']) ? (string) $get['routine_category'] : '',
                            'post_id' => isset($get['post_id']) ? (int) $get['post_id'] : 0,
                            'date_from' => isset($get['date_from']) ? (string) $get['date_from'] : '',
                            'date_to' => isset($get['date_to']) ? (string) $get['date_to'] : '',
                        ]),
                    ],
                ],
                default => ['status' => 400, 'body' => ['ok' => false, 'error' => '不支援的查詢動作。']],
            };
        }

        // POST multipart upload
        if ($action === 'upload_image') {
            $file = $files['image'] ?? null;
            if (!is_array($file) || !isset($file['error'])) {
                throw new SocialMediaException('未收到圖片上傳檔案。');
            }
            if ((int) $file['error'] !== UPLOAD_ERR_OK) {
                throw new SocialMediaException('圖片上傳失敗（錯誤碼 ' . (int) $file['error'] . '）。');
            }
            $tmpPath = (string) ($file['tmp_name'] ?? '');
            if ($tmpPath === '' || !is_file($tmpPath)) {
                throw new SocialMediaException('找不到上傳暫存檔。');
            }
            $bytes = file_get_contents($tmpPath);
            if ($bytes === false) {
                throw new SocialMediaException('無法讀取上傳檔案內容。');
            }
            $stored = social_store_uploaded_image($config, $bytes);

            $replaceKey = trim((string) ($post['replace_object_key'] ?? ''));
            if ($replaceKey !== '' && $replaceKey !== $stored['object_key']) {
                if (social_count_image_references($pdo, $replaceKey) === 0) {
                    try {
                        social_delete_stored_image($config, $replaceKey);
                    } catch (Throwable $e) {
                        error_log('social-scheduler orphan image cleanup warning: ' . $e->getMessage());
                    }
                }
            }

            return ['status' => 200, 'body' => ['ok' => true, 'media' => $stored]];
        }

        $bodyStr = $rawBody ?? (string) file_get_contents('php://input');
        $json = [];
        if (trim($bodyStr) !== '') {
            try {
                $decoded = json_decode($bodyStr, true, 512, JSON_THROW_ON_ERROR);
                if (is_array($decoded)) {
                    $json = $decoded;
                }
            } catch (JsonException) {
                throw new SocialValidationException(['請求內容不是有效的 JSON 格式。']);
            }
        }

        $cleanupOrphan = static function (string $key) use ($config): void {
            if ($key === '') {
                return;
            }
            try {
                social_delete_stored_image($config, $key);
            } catch (Throwable $e) {
                error_log('social-scheduler orphan image cleanup warning: ' . $e->getMessage());
            }
        };

        if ($action === 'save_post') {
            $postId = isset($json['id']) && is_numeric($json['id']) ? (int) $json['id'] : 0;
            if ($postId > 0) {
                $expectedUpdatedAt = trim((string) ($json['expected_updated_at'] ?? $json['updated_at'] ?? ''));
                if ($expectedUpdatedAt === '') {
                    throw new SocialConflictException('缺少貼文版本時間，請重新整理頁面後再儲存。');
                }
                $res = social_update_post($pdo, $config, $user, $postId, $json);
            } else {
                $res = social_create_post($pdo, $config, $user, $json);
            }
            $cleanupOrphan($res['orphaned_image_key']);
            return ['status' => 200, 'body' => ['ok' => true, 'post' => $res['post'], 'notice' => $res['notice']]];
        }

        if ($action === 'submit_post') {
            $postId = (int) ($json['id'] ?? 0);
            if ($postId <= 0) {
                throw new SocialValidationException(['請提供有效的貼文編號。']);
            }
            $res = social_submit_post($pdo, $config, $user, $postId);
            $notif = social_notify_review_requested($config, $res['post']);
            return ['status' => 200, 'body' => ['ok' => true, 'post' => $res['post'], 'notice' => $res['notice'], 'notification' => $notif]];
        }

        if ($action === 'approve_post') {
            $postId = (int) ($json['id'] ?? 0);
            if ($postId <= 0) {
                throw new SocialValidationException(['請提供有效的貼文編號。']);
            }
            $expectedUpdatedAt = trim((string) ($json['expected_updated_at'] ?? $json['updated_at'] ?? ''));
            $res = social_approve_post($pdo, $config, $user, $postId, $expectedUpdatedAt);
            return ['status' => 200, 'body' => ['ok' => true, 'post' => $res['post'], 'notice' => $res['notice']]];
        }

        if ($action === 'reject_post') {
            $postId = (int) ($json['id'] ?? 0);
            if ($postId <= 0) {
                throw new SocialValidationException(['請提供有效的貼文編號。']);
            }
            $expectedUpdatedAt = trim((string) ($json['expected_updated_at'] ?? $json['updated_at'] ?? ''));
            $res = social_reject_post($pdo, $config, $user, $postId, (string) ($json['reason'] ?? ''), $expectedUpdatedAt);
            return ['status' => 200, 'body' => ['ok' => true, 'post' => $res['post'], 'notice' => $res['notice']]];
        }

        if ($action === 'reschedule_post') {
            $postId = (int) ($json['id'] ?? 0);
            if ($postId <= 0) {
                throw new SocialValidationException(['請提供有效的貼文編號。']);
            }
            $expectedUpdatedAt = trim((string) ($json['expected_updated_at'] ?? $json['updated_at'] ?? ''));
            $res = social_reschedule_post($pdo, $config, $user, $postId, (string) ($json['scheduled_at'] ?? ''), $expectedUpdatedAt);
            return ['status' => 200, 'body' => ['ok' => true, 'post' => $res['post'], 'notice' => $res['notice']]];
        }

        if ($action === 'cancel_post') {
            $postId = (int) ($json['id'] ?? 0);
            if ($postId <= 0) {
                throw new SocialValidationException(['請提供有效的貼文編號。']);
            }
            $expectedUpdatedAt = trim((string) ($json['expected_updated_at'] ?? $json['updated_at'] ?? ''));
            $res = social_cancel_post($pdo, $config, $user, $postId, (string) ($json['note'] ?? ''), $expectedUpdatedAt);
            $cleanupOrphan($res['orphaned_image_key']);
            return ['status' => 200, 'body' => ['ok' => true, 'post' => $res['post'], 'notice' => $res['notice']]];
        }

        if ($action === 'retry_post') {
            $postId = (int) ($json['id'] ?? 0);
            if ($postId <= 0) {
                throw new SocialValidationException(['請提供有效的貼文編號。']);
            }
            $expectedUpdatedAt = trim((string) ($json['expected_updated_at'] ?? $json['updated_at'] ?? ''));
            $res = social_retry_post($pdo, $config, $user, $postId, $expectedUpdatedAt);
            return ['status' => 200, 'body' => ['ok' => true, 'post' => $res['post'], 'notice' => $res['notice'], 'retried_count' => $res['retried_count']]];
        }

        if ($action === 'remove_image') {
            $key = trim((string) ($json['object_key'] ?? ''));
            if ($key === '') {
                return ['status' => 200, 'body' => ['ok' => true, 'deleted' => false]];
            }
            $deleted = false;
            if (social_count_image_references($pdo, $key) === 0) {
                $deleted = social_delete_stored_image($config, $key);
            }
            return ['status' => 200, 'body' => ['ok' => true, 'deleted' => $deleted]];
        }

        return ['status' => 400, 'body' => ['ok' => false, 'error' => '不支援的寫入動作。']];
    } catch (SocialAuthException $e) {
        return ['status' => 403, 'body' => ['ok' => false, 'error' => $e->getMessage()]];
    } catch (SocialValidationException $e) {
        return ['status' => 400, 'body' => ['ok' => false, 'error' => $e->getMessage(), 'errors' => $e->errors]];
    } catch (SocialMediaException $e) {
        return ['status' => 400, 'body' => ['ok' => false, 'error' => $e->getMessage()]];
    } catch (SocialNotFoundException $e) {
        return ['status' => 404, 'body' => ['ok' => false, 'error' => $e->getMessage()]];
    } catch (SocialConflictException $e) {
        return ['status' => 409, 'body' => ['ok' => false, 'error' => $e->getMessage()]];
    } catch (Throwable $e) {
        error_log('social-scheduler api error: ' . $e->getMessage());
        return ['status' => 500, 'body' => ['ok' => false, 'error' => '系統發生內部錯誤，請稍後再試或聯絡管理員。']];
    }
}

if (PHP_SAPI !== 'cli' && realpath($_SERVER['SCRIPT_FILENAME'] ?? '') === __FILE__) {
    header('Content-Type: application/json; charset=utf-8');
    header('X-Content-Type-Options: nosniff');
    header('Cache-Control: no-store');

    try {
        $config = social_load_config();
        $pdo = social_open_db($config);
        $res = social_handle_api_request($config, $pdo, $_SERVER, $_GET, $_POST, $_FILES);
        http_response_code($res['status']);
        echo json_encode($res['body'], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
    } catch (Throwable $e) {
        error_log('social-scheduler api bootstrap error: ' . $e->getMessage());
        http_response_code(500);
        echo json_encode(['ok' => false, 'error' => '系統設定載入失敗，請聯絡管理員檢查伺服器日誌。'], JSON_UNESCAPED_UNICODE);
    }
}
