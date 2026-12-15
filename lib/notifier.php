<?php
declare(strict_types=1);

/**
 * Pluggable approval notification interface (W2 scaffold; full drivers implemented in W3).
 *
 * Security rule (W1 spec Section 3.C.2):
 * External notifications MUST send only text summary + platform review URL.
 * They MUST NEVER include interactive external approve/reject actions bypassing SSO.
 */

/**
 * Send a review notification (text + link only).
 *
 * @param array<string, mixed> $config
 * @param array<string, mixed> $post
 * @return array{sent: bool, driver: string, message: string}
 */
function social_notify_review_requested(array $config, array $post): array
{
    $driver = (string) ($config['notifier']['driver'] ?? 'none');
    $baseUrl = rtrim((string) ($config['app_base_url'] ?? ''), '/');
    $postId = (int) ($post['id'] ?? 0);
    $reviewUrl = ($baseUrl !== '' ? $baseUrl : '') . "/index.php?tab=approval&post_id={$postId}";

    if ($driver === 'none' || $driver === '') {
        return [
            'sent' => false,
            'driver' => 'none',
            'message' => "Notifier disabled (review link: {$reviewUrl})",
        ];
    }

    // W3 will implement webhook / email / telegram dispatchers under the same notification-only contract.
    return [
        'sent' => false,
        'driver' => $driver,
        'message' => "Notifier driver '{$driver}' scheduled for W3 implementation (review link: {$reviewUrl})",
    ];
}
