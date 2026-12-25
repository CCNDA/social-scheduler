<?php
declare(strict_types=1);

/**
 * Pluggable review notification interface (W3).
 *
 * Security invariant (W1 spec Section 3.C.2):
 * - External notifications MUST send ONLY plain text summary + platform review URL.
 * - They MUST NEVER include interactive external approve/reject buttons or callback tokens
 *   that bypass the sole SSO/Zero-Trust Email identity source.
 *
 * Supported drivers via `.env` (`NOTIFIER_DRIVER`):
 *   none     - disabled (default)
 *   webhook  - JSON POST {text, review_url, post_id, title} to NOTIFIER_TARGET (https://)
 *   email    - PHP mail() to NOTIFIER_TARGET address
 *   telegram - Telegram sendMessage (plain text only, NO reply_markup) using
 *              NOTIFIER_TARGET="bot_token|chat_id" or env NOTIFIER_TELEGRAM_BOT_TOKEN + NOTIFIER_TARGET=chat_id
 */

/**
 * Mask secret-like strings before returning/logging notification errors.
 */
function social_notifier_mask_secret(string $text): string
{
    $masked = preg_replace('/bot\d+:[A-Za-z0-9_-]{20,}/', 'bot***REDACTED***', $text) ?? $text;
    $masked = preg_replace('/(access_token|token|secret|authorization)[=:\s]+[^\s&"\']+/i', '$1=***REDACTED***', $masked) ?? $masked;
    return $masked;
}

/**
 * Build plain-text review notification payload (no interactive approve callbacks).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $post
 * @return array{post_id: int, title: string, review_url: string, text: string}
 */
function social_build_review_notification(array $config, array $post): array
{
    $site = $config['site'] ?? [];
    $appTitle = (string) ($site['app_title'] ?? '社群排程與核可');
    $baseUrl = rtrim((string) ($config['app_base_url'] ?? ''), '/');
    $postId = (int) ($post['id'] ?? 0);
    $title = (string) ($post['title'] ?? '');
    $scheduledAt = (string) ($post['scheduled_at'] ?? '');
    $createdBy = (string) ($post['created_by'] ?? '');

    $reviewUrl = ($baseUrl !== '' ? $baseUrl : '') . "/index.php?tab=approval&post_id={$postId}";
    $lines = [
        "【{$appTitle}】有新的非例行貼文等待核可",
        "編號：#{$postId}",
        "標題：{$title}",
        "預定時間：{$scheduledAt}",
        "送審人：{$createdBy}",
        "請登入平台檢視並核可／退回：{$reviewUrl}",
    ];

    return [
        'post_id' => $postId,
        'title' => $title,
        'review_url' => $reviewUrl,
        'text' => implode("\n", $lines),
    ];
}

/**
 * Dispatch a review notification through the configured driver (supports injectable transport for unit tests).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $post
 * @param callable|null $httpTransport Optional fn(string $url, array $headers, string $jsonBody): array{status:int, error:string}
 * @return array{sent: bool, driver: string, review_url: string, message: string}
 */
function social_notify_review_requested(array $config, array $post, ?callable $httpTransport = null): array
{
    $driver = strtolower(trim((string) ($config['notifier']['driver'] ?? 'none')));
    $target = trim((string) ($config['notifier']['target'] ?? ''));
    $payload = social_build_review_notification($config, $post);

    if ($driver === '' || $driver === 'none') {
        return [
            'sent' => false,
            'driver' => 'none',
            'review_url' => $payload['review_url'],
            'message' => '通知驅動已停用（NOTIFIER_DRIVER=none）',
        ];
    }

    $sendJson = $httpTransport ?? static function (string $url, array $headers, string $jsonBody): array {
        if (!extension_loaded('curl')) {
            return ['status' => 0, 'error' => 'Missing PHP curl extension'];
        }
        $ch = curl_init($url);
        if ($ch === false) {
            return ['status' => 0, 'error' => 'Failed to initialize cURL'];
        }
        curl_setopt_array($ch, [
            CURLOPT_POST => true,
            CURLOPT_HTTPHEADER => $headers,
            CURLOPT_POSTFIELDS => $jsonBody,
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_TIMEOUT => 10,
            CURLOPT_CONNECTTIMEOUT => 5,
        ]);
        curl_exec($ch);
        $errno = curl_errno($ch);
        $err = curl_error($ch);
        $status = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
        curl_close($ch);
        return ['status' => $status, 'error' => $errno !== 0 ? $err : ''];
    };

    if ($driver === 'webhook') {
        if (!preg_match('#^https://#i', $target)) {
            return [
                'sent' => false,
                'driver' => 'webhook',
                'review_url' => $payload['review_url'],
                'message' => 'Webhook 目標網址必須使用 https://',
            ];
        }
        $body = (string) json_encode([
            'event' => 'review_requested',
            'post_id' => $payload['post_id'],
            'title' => $payload['title'],
            'review_url' => $payload['review_url'],
            'text' => $payload['text'],
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $res = $sendJson($target, ['Content-Type: application/json; charset=utf-8'], $body);
        $ok = ($res['error'] === '' && $res['status'] >= 200 && $res['status'] < 300);
        return [
            'sent' => $ok,
            'driver' => 'webhook',
            'review_url' => $payload['review_url'],
            'message' => $ok ? '已發送 Webhook 審核通知' : social_notifier_mask_secret("Webhook 通知失敗（HTTP {$res['status']} {$res['error']}）"),
        ];
    }

    if ($driver === 'telegram') {
        // Strictly plain-text sendMessage with NO reply_markup (no external approve buttons).
        $botToken = '';
        $chatId = '';
        if (str_contains($target, '|')) {
            [$botToken, $chatId] = explode('|', $target, 2);
            $botToken = trim($botToken);
            $chatId = trim($chatId);
        } else {
            $botToken = trim((string) (getenv('NOTIFIER_TELEGRAM_BOT_TOKEN') ?: ''));
            $chatId = $target;
        }
        if ($botToken === '' || $chatId === '') {
            return [
                'sent' => false,
                'driver' => 'telegram',
                'review_url' => $payload['review_url'],
                'message' => 'Telegram 通知缺少 bot token 或 chat_id',
            ];
        }
        $url = "https://api.telegram.org/bot{$botToken}/sendMessage";
        $body = (string) json_encode([
            'chat_id' => $chatId,
            'text' => $payload['text'],
            'disable_web_page_preview' => true,
        ], JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES);
        $res = $sendJson($url, ['Content-Type: application/json; charset=utf-8'], $body);
        $ok = ($res['error'] === '' && $res['status'] >= 200 && $res['status'] < 300);
        return [
            'sent' => $ok,
            'driver' => 'telegram',
            'review_url' => $payload['review_url'],
            'message' => $ok ? '已發送 Telegram 純文字審核通知（含平台連結）' : social_notifier_mask_secret("Telegram 通知失敗（HTTP {$res['status']} {$res['error']}）"),
        ];
    }

    if ($driver === 'email') {
        if (filter_var($target, FILTER_VALIDATE_EMAIL) === false) {
            return [
                'sent' => false,
                'driver' => 'email',
                'review_url' => $payload['review_url'],
                'message' => 'Email 通知目標信箱格式無效',
            ];
        }
        $subject = '=?UTF-8?B?' . base64_encode("待核可貼文 #{$payload['post_id']}：{$payload['title']}") . '?=';
        $headers = "Content-Type: text/plain; charset=UTF-8\r\nContent-Transfer-Encoding: 8bit";
        $sent = @mail($target, $subject, $payload['text'], $headers);
        return [
            'sent' => (bool) $sent,
            'driver' => 'email',
            'review_url' => $payload['review_url'],
            'message' => $sent ? '已寄送 Email 審核通知' : 'Email 寄送失敗（mail() 回傳 false）',
        ];
    }

    return [
        'sent' => false,
        'driver' => $driver,
        'review_url' => $payload['review_url'],
        'message' => "不支援的通知驅動：{$driver}",
    ];
}
