<?php
declare(strict_types=1);

/**
 * Main web entrypoint for Social Scheduler (Warroom Overview + Editor, Calendar, Approval & Immutable Audit).
 *
 * All branding, theme colors, channels, roles, and quick publish times are injected
 * exclusively from external configuration files (`SOCIAL_CONFIG_DIR`).
 */

require_once dirname(__DIR__) . '/lib/config.php';
require_once dirname(__DIR__) . '/lib/html.php';
require_once dirname(__DIR__) . '/lib/auth.php';
require_once dirname(__DIR__) . '/lib/store.php';
require_once dirname(__DIR__) . '/lib/warroom.php';

/**
 * @param array<string, mixed> $config
 * @param array<string, mixed> $user
 * @param list<array<string, mixed>> $posts
 * @param list<array<string, mixed>> $auditLogs
 * @param array<string, mixed>|null $warroom
 */
function social_render_main_page(
    array $config,
    array $user,
    array $posts,
    array $auditLogs,
    string $csrfToken,
    ?array $warroom = null
): string {
    $site = $config['site'];
    $channels = $config['channels'];
    $roles = $config['roles'];
    $tz = new DateTimeZone((string) $config['timezone']);
    $now = new DateTimeImmutable('now', $tz);
    $defaultDate = $now->modify('+1 day')->format('Y-m-d');
    $defaultTime = $site['quick_publish_times'][2] ?? $site['quick_publish_times'][0] ?? '19:00';

    $warroomData = $warroom ?? social_warroom_load_from_posts($config, $posts, $now);
    $warroomCount = count(is_array($warroomData['channels'] ?? null) ? $warroomData['channels'] : []);

    $shortName = (string) ($site['org_short_name'] ?: $site['org_name']);
    $brandMarkText = mb_strtoupper(mb_substr($shortName, 0, 2, 'UTF-8'), 'UTF-8');

    $bootstrapPayload = [
        'csrfToken' => $csrfToken,
        'timezone' => $config['timezone'],
        'today' => $now->format('Y-m-d'),
        'defaultDate' => $defaultDate,
        'defaultTime' => $defaultTime,
        'mediaDriver' => $config['media']['driver'],
        'user' => [
            'email' => $user['email'],
            'role' => $user['role'],
            'display_role' => $user['display_role'],
            'can_write' => (bool) $user['can_write'],
            'can_self_approve_routine' => (bool) $user['can_self_approve_routine'],
            'can_approve_nonroutine' => (bool) $user['can_approve_nonroutine'],
        ],
        'site' => [
            'org_name' => $site['org_name'],
            'org_short_name' => $shortName,
            'brand_mark' => $brandMarkText,
            'quick_publish_times' => $site['quick_publish_times'],
        ],
        'channels' => array_map(static fn(array $c): array => [
            'key' => $c['key'],
            'name' => $c['name'],
            'fb_enabled' => $c['fb_enabled'],
            'ig_enabled' => $c['ig_enabled'],
            'ig_username' => $c['ig_username'],
            'threads_enabled' => !empty($c['threads_enabled']),
            'threads_username' => (string) ($c['threads_username'] ?? ''),
            'telegram_enabled' => !empty($c['telegram_enabled']),
            'telegram_public_username' => (string) ($c['telegram_public_username'] ?? ''),
            'discord_enabled' => !empty($c['discord_enabled']),
            'discord_channel_name' => (string) ($c['discord_channel_name'] ?? ''),
            'note' => $c['note'],
        ], $channels),
        'routineCategories' => $roles['routine_categories'],
        'approverDisplayName' => $roles['approver_display_name'],
        'editorDisplayName' => $roles['editor_display_name'],
        'posts' => $posts,
        'auditLogs' => $auditLogs,
        'warroom' => $warroomData,
    ];

    $bootstrapJson = json_encode(
        $bootstrapPayload,
        JSON_UNESCAPED_UNICODE | JSON_UNESCAPED_SLASHES | JSON_HEX_TAG | JSON_HEX_AMP | JSON_HEX_APOS | JSON_HEX_QUOT
    );

    $pendingCount = 0;
    foreach ($posts as $p) {
        if (($p['status'] ?? '') === 'pending_approval') {
            $pendingCount++;
        }
    }

    ob_start();
    ?><!DOCTYPE html>
<html lang="<?= h((string) $site['language']) ?>">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="robots" content="noindex, nofollow">
<title><?= h((string) $site['app_title']) ?> — <?= h((string) $site['org_name']) ?></title>
<?= social_render_theme_css($site) ?>
<link rel="stylesheet" href="assets/app.css?v=<?= h((string) $config['version']) ?>">
</head>
<body>
<a class="skip" href="#main">跳到主要內容</a>

<?php if (!empty($config['using_examples']) || !empty($user['is_dev_fallback'])): ?>
<div class="env-banner" role="region" aria-label="設定環境提醒">
  <div class="wrap env-banner-inner">
    <?php if (!empty($config['using_examples'])): ?>
      <span>目前使用範例設定檔（<?= h(implode(', ', $config['using_examples'])) ?>）；正式部署請透過 SOCIAL_CONFIG_DIR 注入組織設定。</span>
    <?php endif; ?>
    <?php if (!empty($user['is_dev_fallback'])): ?>
      <span>本機開發模式（DEV_AUTH_EMAIL=<?= h((string) $user['email']) ?>）</span>
    <?php endif; ?>
  </div>
</div>
<?php endif; ?>

<header>
  <div class="wrap">
    <div class="topbar">
      <div class="brand-row">
        <?php if ($site['logo_url'] !== ''): ?>
          <img class="brand-logo" src="<?= h((string) $site['logo_url']) ?>" alt="<?= h((string) $site['org_name']) ?> 標誌">
        <?php else: ?>
          <span class="brand-mark" aria-hidden="true"><?= h($brandMarkText) ?></span>
        <?php endif; ?>
        <div class="brand-text">
          <h1><?= h((string) $site['app_title']) ?></h1>
          <p class="subtitle">
            <?= h((string) $site['org_name']) ?>
            <?php if ($site['app_subtitle'] !== ''): ?>
              ・ <?= h((string) $site['app_subtitle']) ?>
            <?php endif; ?>
          </p>
        </div>
      </div>
      <div class="user-pill">
        目前登入：<strong><?= h((string) $user['display_role']) ?></strong>
        <span class="user-email">（<?= h((string) $user['email']) ?>）</span>
      </div>
    </div>

    <nav class="tabs" role="tablist" aria-label="功能分頁">
      <button type="button" class="tab-btn" role="tab" id="tab-warroom" aria-selected="true" aria-controls="view-warroom" tabindex="0">
        社群總覽 <span class="tab-count" id="cnt-warroom"><?= $warroomCount ?></span>
      </button>
      <button type="button" class="tab-btn" role="tab" id="tab-compose" aria-selected="false" aria-controls="view-compose" tabindex="-1">貼文編輯</button>
      <button type="button" class="tab-btn" role="tab" id="tab-calendar" aria-selected="false" aria-controls="view-calendar" tabindex="-1">
        發文日曆 <span class="tab-count" id="cnt-cal"><?= count($posts) ?></span>
      </button>
      <button type="button" class="tab-btn" role="tab" id="tab-approval" aria-selected="false" aria-controls="view-approval" tabindex="-1">
        待核可與稽核 <span class="tab-count" id="cnt-pending"><?= $pendingCount ?></span>
      </button>
    </nav>
  </div>
</header>

<main class="wrap" id="main">
  <div id="feedback-box" class="alert hidden" role="status" aria-live="polite"></div>

  <section id="view-warroom" class="panel" role="tabpanel" aria-labelledby="tab-warroom">
    <div id="warroom-root"><?= social_render_warroom_body($warroomData) ?></div>
  </section>

  <section id="view-compose" class="hidden" role="tabpanel" aria-labelledby="tab-compose">
    <div class="compose-grid">
      <form id="post-form" class="panel" novalidate>
        <div class="form-hd">
          <div>
            <h2 id="form-heading">建立新貼文</h2>
            <p class="hint" id="form-hint">寫好文案、選粉專與排程時間即可送出或先存草稿。僅發 FB 可不附圖；勾選 IG 時須附一張圖片（後端驗證格式並轉存乾淨 .jpg）。</p>
          </div>
          <button type="button" class="btn btn-secondary btn-sm hidden" id="btn-new-post">改建新貼文</button>
        </div>

        <input type="hidden" id="post-id" name="id" value="">
        <input type="hidden" id="post-updated-at" name="expected_updated_at" value="">
        <input type="hidden" id="image-object-key" name="image_object_key" value="">
        <input type="hidden" id="image-public-url" name="image_public_url" value="">

        <div id="edit-status-banner" class="alert alert-info hidden"></div>

        <?php if (empty($user['can_write'])): ?>
        <div class="alert alert-info">
          目前為唯讀成員身分，僅可檢視社群總覽、發文日曆、待核可與稽核紀錄，無法新增、編輯或核可貼文。
        </div>
        <?php endif; ?>

        <fieldset class="field">
          <legend class="lbl">發布粉專與平台 <span class="req">*</span></legend>
          <div class="channel-list" id="channel-list">
            <?php foreach ($channels as $idx => $ch): ?>
              <?php
                $metaParts = [];
                if ($ch['ig_enabled'] && $ch['ig_username'] !== '') {
                    $metaParts[] = 'IG：@' . ltrim((string) $ch['ig_username'], '@');
                }
                if (!empty($ch['threads_enabled']) && !empty($ch['threads_username'])) {
                    $metaParts[] = 'Threads：@' . ltrim((string) $ch['threads_username'], '@');
                }
                if (!empty($ch['telegram_enabled']) && !empty($ch['telegram_public_username'])) {
                    $metaParts[] = 'Telegram：@' . ltrim((string) $ch['telegram_public_username'], '@');
                }
                if (!empty($ch['discord_enabled']) && !empty($ch['discord_channel_name'])) {
                    $metaParts[] = 'Discord：#' . ltrim((string) $ch['discord_channel_name'], '#');
                }
                if ($ch['note'] !== '') {
                    $metaParts[] = (string) $ch['note'];
                }
                $defaultChecked = ($idx === 0 && $ch['fb_enabled']);
              ?>
              <div class="channel-row">
                <div class="channel-info">
                  <div class="channel-name"><?= h((string) $ch['name']) ?></div>
                  <?php if ($metaParts !== []): ?>
                    <div class="channel-note"><?= h(implode(' ・ ', $metaParts)) ?></div>
                  <?php endif; ?>
                </div>
                <div class="channel-checks">
                  <?php if ($ch['fb_enabled']): ?>
                    <label class="chk-pill<?= $defaultChecked ? ' is-checked' : '' ?>">
                      <input type="checkbox" name="target" value="<?= h((string) $ch['key']) ?>:fb"<?= $defaultChecked ? ' checked' : '' ?>> FB
                    </label>
                  <?php else: ?>
                    <span class="chk-pill is-disabled" aria-disabled="true">無 FB</span>
                  <?php endif; ?>
                  <?php if ($ch['ig_enabled']): ?>
                    <label class="chk-pill">
                      <input type="checkbox" name="target" value="<?= h((string) $ch['key']) ?>:ig"> IG
                    </label>
                  <?php else: ?>
                    <span class="chk-pill is-disabled" aria-disabled="true">無 IG</span>
                  <?php endif; ?>
                  <?php if (!empty($ch['threads_enabled'])): ?>
                    <label class="chk-pill">
                      <input type="checkbox" name="target" value="<?= h((string) $ch['key']) ?>:threads"> Threads
                    </label>
                  <?php endif; ?>
                  <?php if (!empty($ch['telegram_enabled'])): ?>
                    <label class="chk-pill">
                      <input type="checkbox" name="target" value="<?= h((string) $ch['key']) ?>:telegram"> Telegram
                    </label>
                  <?php endif; ?>
                  <?php if (!empty($ch['discord_enabled'])): ?>
                    <label class="chk-pill">
                      <input type="checkbox" name="target" value="<?= h((string) $ch['key']) ?>:discord"> Discord
                    </label>
                  <?php endif; ?>
                </div>
              </div>
            <?php endforeach; ?>
          </div>
        </fieldset>

        <fieldset class="field">
          <legend class="lbl">核可方式 <span class="req">*</span></legend>
          <div class="radio-group">
            <label class="radio-card is-selected" id="card-routine">
              <input type="radio" name="is_routine" value="1" checked>
              <span>
                <strong>例行貼文</strong>
                <span>授權編輯可自核排程，並完整留存自核類別稽核紀錄</span>
              </span>
            </label>
            <label class="radio-card" id="card-nonroutine">
              <input type="radio" name="is_routine" value="0">
              <span>
                <strong>非例行貼文</strong>
                <span>重要公告或合作訊息，須送<?= h((string) $roles['approver_display_name']) ?>核可</span>
              </span>
            </label>
          </div>
          <div id="routine-cat-wrap" class="sub-field">
            <label class="lbl" for="routine-cat">例行類別</label>
            <select id="routine-cat" name="routine_category">
              <?php foreach ($roles['routine_categories'] as $cat): ?>
                <option value="<?= h((string) $cat['key']) ?>"><?= h((string) $cat['label']) ?></option>
              <?php endforeach; ?>
            </select>
          </div>
        </fieldset>

        <div class="field">
          <label class="lbl" for="post-title">日曆顯示標題（內部辨識用，限 60 字） <span class="req">*</span></label>
          <input type="text" id="post-title" name="title" maxlength="60" placeholder="例如：本週線上讀書會預告">
          <div class="field-meta"><span id="title-count">0／60 字</span></div>
        </div>

        <div class="field">
          <label class="lbl" for="post-body">貼文主文案 <span class="req">*</span></label>
          <textarea id="post-body" name="body" placeholder="請輸入貼文內容，段落間留空行方便手機閱讀。"></textarea>
          <div class="field-meta">
            <span id="char-count">主文案 0 字｜IG 有效文案 0／2,200 字</span>
            <span>儲存前自動保留段落空行</span>
          </div>

          <details class="opt-box" id="ig-override-box">
            <summary>展開：另外填寫 IG 專用文案（選填，上限 2,200 字）</summary>
            <p class="hint sub-hint">若 IG 需要精簡連結或補充標籤可填寫於此；留空則沿用上方主文案。</p>
            <textarea id="ig-body" name="ig_body_override" class="ig-textarea" aria-label="IG 專用文案（選填，上限 2,200 字）" placeholder="選填：留空代表與上方主文案相同"></textarea>
          </details>
        </div>

        <div class="field">
          <label class="lbl" for="post-link">附加連結（選填，僅 FB 使用，限 https://）</label>
          <input type="url" id="post-link" name="link_url" placeholder="https://example.org/...">
          <div class="field-meta">
            <span id="link-photo-hint">選填：若附圖則自動附於 FB 文末；未附圖則發 FB 連結預覽卡。</span>
          </div>
        </div>

        <div class="field">
          <label class="lbl" for="post-image">貼文圖片 <span id="img-req-mark">（選填，僅發 FB 可不附圖）</span></label>
          <div class="upload-box">
            <div class="upload-actions">
              <input type="file" id="post-image" accept="image/jpeg,image/png,image/webp" <?= empty($user['can_write']) ? 'disabled' : '' ?>>
              <button type="button" class="btn btn-secondary btn-sm hidden" id="btn-clear-img" <?= empty($user['can_write']) ? 'disabled' : '' ?>>移除圖片</button>
            </div>
            <div class="upload-status hidden" id="upload-status"></div>
            <div class="upload-preview hidden" id="upload-preview">
              <div class="upload-thumb" id="upload-thumb">JPG</div>
              <div class="upload-meta">
                <div class="upload-name" id="upload-name"></div>
                <div class="upload-sub" id="upload-sub">已轉存為乾淨 .jpg</div>
              </div>
            </div>
          </div>
        </div>

        <div class="field">
          <label class="lbl" for="sched-date">預定發布時間（<?= h((string) $config['timezone']) ?>） <span class="req">*</span></label>
          <div class="time-row">
            <input type="date" id="sched-date" aria-label="預定發布日期" value="<?= h($defaultDate) ?>">
            <input type="time" id="sched-time" aria-label="預定發布時間" value="<?= h($defaultTime) ?>" step="300">
          </div>
          <div class="quick-times" aria-label="常用發布時段">
            <?php foreach ($site['quick_publish_times'] as $qt): ?>
              <button type="button" class="chip-btn" data-time="<?= h((string) $qt) ?>"><?= h((string) $qt) ?></button>
            <?php endforeach; ?>
          </div>
        </div>

        <div class="btn-row">
          <button type="button" class="btn btn-primary" id="btn-submit-main" <?= empty($user['can_write']) ? 'disabled' : '' ?>>例行貼文自核並排程</button>
          <button type="submit" class="btn btn-secondary" id="btn-save-draft" <?= empty($user['can_write']) ? 'disabled' : '' ?>>儲存草稿</button>
          <button type="button" class="btn btn-secondary" id="btn-reset-form">清空表單</button>
        </div>
      </form>

      <aside class="preview-box" aria-label="手機貼文預覽">
        <div class="preview-hd">
          <h3>手機發文預覽</h3>
          <div class="seg seg-sm" role="group" aria-label="預覽平台切換">
            <button type="button" id="pv-mode-fb" aria-pressed="true">FB</button>
            <button type="button" id="pv-mode-ig" aria-pressed="false">IG</button>
          </div>
        </div>
        <p class="hint preview-hint">確認換行與圖片呈現，避免手機版文字擠在一起。</p>
        <div class="phone-frame">
          <div class="phone-hd">
            <span class="phone-avatar" aria-hidden="true"><?= h($brandMarkText) ?></span>
            <div class="phone-hd-text">
              <div class="phone-page" id="pv-pages">尚未選擇粉專</div>
              <div class="phone-time" id="pv-time">預計 <?= h($defaultDate . ' ' . $defaultTime) ?> 發布</div>
            </div>
          </div>
          <div class="phone-body" id="pv-body">（尚未輸入貼文文案）</div>
          <div class="phone-img" id="pv-img">未附圖片（純文字僅支援 FB）</div>
        </div>
      </aside>
    </div>
  </section>

  <section id="view-calendar" class="panel hidden" role="tabpanel" aria-labelledby="tab-calendar">
    <div class="cal-toolbar">
      <div>
        <h2 id="cal-heading">發文日曆</h2>
        <p class="hint cal-hint">月檢視看整月排程密度，點日期跳到該週；週檢視電腦版顯示七欄、手機改為逐日卡片，點擊貼文可載入編輯。</p>
      </div>
      <div class="cal-controls">
        <div class="seg" role="group" aria-label="日曆檢視切換">
          <button type="button" id="cal-mode-month" aria-pressed="false">月檢視</button>
          <button type="button" id="cal-mode-week" aria-pressed="true">週檢視</button>
          <button type="button" id="cal-mode-list" aria-pressed="false">全部清單</button>
        </div>
      </div>
    </div>

    <div class="cal-nav-row" id="cal-week-nav">
      <div class="btn-group">
        <button type="button" class="btn btn-secondary btn-sm" id="btn-prev-week">上一週</button>
        <button type="button" class="btn btn-secondary btn-sm" id="btn-this-week">本週</button>
        <button type="button" class="btn btn-secondary btn-sm" id="btn-next-week">下一週</button>
      </div>
      <div class="cal-range-label" id="cal-range-label"></div>
    </div>

    <div class="filter-bar" id="cal-filters">
      <select id="filter-status" aria-label="依狀態篩選">
        <option value="all">全部狀態</option>
        <option value="draft">草稿</option>
        <option value="pending_approval">待核可</option>
        <option value="scheduled">已核可排程</option>
        <option value="publishing">發布中</option>
        <option value="published">已發布</option>
        <option value="partial_failed">部分失敗</option>
        <option value="failed">發布失敗</option>
        <option value="cancelled">已取消</option>
      </select>
      <select id="filter-channel" aria-label="依粉專篩選">
        <option value="all">全部粉專</option>
        <?php foreach ($channels as $ch): ?>
          <option value="<?= h((string) $ch['key']) ?>"><?= h((string) $ch['name']) ?></option>
        <?php endforeach; ?>
      </select>
    </div>

    <div id="calendar-container"></div>
  </section>

  <section id="view-approval" class="panel hidden" role="tabpanel" aria-labelledby="tab-approval">
    <h2>待核可與排程管理</h2>
    <p class="hint">依緊急程度分區顯示（待核可置頂 → 失敗待處理 → 已核可排程）；從通知連結進入會自動定位並高亮對應貼文。</p>
    <div id="approval-deeplink-notice" class="alert alert-info deeplink-notice hidden" role="status" aria-live="polite"></div>
    <div id="approval-queue" class="approval-queue-wrap"></div>

    <hr class="section-sep">

    <h2>不可變稽核紀錄（支援自核清單篩選）</h2>
    <p class="hint">所有建立、送審、自核、主管核可、退回、核可後修改、改時、取消與發布結果均由資料庫層級鎖定只可追加。</p>

    <div class="filter-bar">
      <select id="audit-filter-type" aria-label="依核可類型篩選">
        <option value="all">全部核可類型</option>
        <option value="self_routine">編輯自核（self_routine）</option>
        <option value="approver">主管核可（approver）</option>
      </select>
      <select id="audit-filter-cat" aria-label="依例行類別篩選">
        <option value="all">全部例行類別</option>
        <?php foreach ($roles['routine_categories'] as $cat): ?>
          <option value="<?= h((string) $cat['key']) ?>"><?= h((string) $cat['label']) ?></option>
        <?php endforeach; ?>
      </select>
    </div>

    <div id="audit-list" class="post-list"></div>
  </section>
</main>

<footer>
  <div class="ft-inner">
    <span><?= h((string) ($site['footer_copyright'] ?: $site['org_name'])) ?></span>
    <span>Social Scheduler v<?= h((string) $config['version']) ?><?= $site['footer_note'] !== '' ? ' ・ ' . h((string) $site['footer_note']) : '' ?></span>
  </div>
</footer>

<script id="social-bootstrap" type="application/json"><?= $bootstrapJson ?></script>
<script src="assets/calendar.js?v=<?= h((string) $config['version']) ?>" defer></script>
<script src="assets/approval.js?v=<?= h((string) $config['version']) ?>" defer></script>
<script src="assets/app.js?v=<?= h((string) $config['version']) ?>" defer></script>
</body>
</html>
<?php
    return (string) ob_get_clean();
}

if (PHP_SAPI !== 'cli' && realpath($_SERVER['SCRIPT_FILENAME'] ?? '') === __FILE__) {
    try {
        $config = social_load_config();
    } catch (Throwable $e) {
        error_log('social-scheduler config load error: ' . $e->getMessage());
        social_render_error_page('設定檔載入錯誤', '無法載入系統設定檔，請聯絡管理員檢查伺服器日誌與設定檔格式。', 500);
        exit;
    }

    try {
        $user = social_resolve_user($config, $_SERVER);
        social_require_capability($user, 'view');
        $pdo = social_open_db($config);
        $posts = social_list_posts($pdo);
        $auditLogs = social_list_audit_logs($pdo);
        $warroom = social_warroom_load($config, $pdo);
        $csrf = social_csrf_token();

        header('Content-Type: text/html; charset=utf-8');
        header('X-Content-Type-Options: nosniff');
        header('X-Frame-Options: DENY');
        header('Referrer-Policy: same-origin');
        echo social_render_main_page($config, $user, $posts, $auditLogs, $csrf, $warroom);
    } catch (SocialAuthException) {
        social_render_error_page('存取受限（403）', '請透過組織 SSO 登入後再存取本平台（服務權杖與未登入請求無權存取）。', 403);
    } catch (Throwable $e) {
        error_log('social-scheduler index error: ' . $e->getMessage());
        social_render_error_page('系統發生錯誤', '無法啟動社群管理平台，請聯絡管理員檢查伺服器日誌與 PHP 擴充套件（pdo_sqlite / gd）。', 500);
    }
}
