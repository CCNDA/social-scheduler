/* Social Scheduler frontend logic (Warroom + W2 + W3) — Vanilla JS, zero dependencies, DOM-safe rendering */
(function () {
  'use strict';

  var bootEl = document.getElementById('social-bootstrap');
  if (!bootEl) return;
  var BOOT = JSON.parse(bootEl.textContent || '{}');
  var CAL = window.SocialCalendar || null;
  var APPR = window.SocialApproval || null;

  var STATUS_LABELS = {
    draft: '草稿',
    pending_approval: '待核可',
    scheduled: '已核可排程',
    publishing: '發布中',
    published: '已發布',
    partial_failed: '部分失敗',
    failed: '發布失敗',
    cancelled: '已取消'
  };

  var ACTION_LABELS = {
    create: '建立草稿',
    edit: '修改貼文',
    submit: '送交核可',
    approve_self: '編輯例行自核',
    approve_approver: '主管核可',
    reject: '退回草稿',
    edit_after_approve: '核可後修改退回草稿',
    reschedule: '調整排程時間',
    cancel: '取消排程',
    dispatch_ok: '發布成功',
    dispatch_fail: '發布失敗',
    retry: '重試發布'
  };

  var WARROOM_STATUS_LABELS = {
    ok: '正常',
    token_expiring: '權杖將到期',
    auth_failed: '認證失敗',
    error: '異常',
    unknown: '未知'
  };

  var WARROOM_PLATFORM_LABELS = {
    fb: 'FB',
    ig: 'IG',
    threads: 'Threads',
    telegram: 'TG',
    discord: 'Discord',
    linkedin: 'LinkedIn',
    whatsapp: 'WhatsApp',
    x: 'X',
    youtube: 'YouTube'
  };

  var LOCKED_STATUSES = ['publishing', 'published', 'partial_failed', 'failed', 'cancelled'];
  var CHANNELS_BY_KEY = {};
  (BOOT.channels || []).forEach(function (ch) { CHANNELS_BY_KEY[ch.key] = ch; });
  var CATS_BY_KEY = {};
  (BOOT.routineCategories || []).forEach(function (c) { CATS_BY_KEY[c.key] = c.label; });

  var state = {
    tab: 'warroom',
    previewMode: 'fb',
    calMode: 'week',
    weekStart: mondayOf(BOOT.today || new Date().toISOString().slice(0, 10)),
    monthStart: CAL ? CAL.monthStartOf(BOOT.today || new Date().toISOString().slice(0, 10)) : '',
    filterStatus: 'all',
    filterChannel: 'all',
    auditType: 'all',
    auditCat: 'all',
    queueFilter: 'all',
    scheduledOpen: null,
    highlightedPostId: null,
    warroomFilter: 'all',
    editingPost: null,
    posts: Array.isArray(BOOT.posts) ? BOOT.posts : [],
    auditLogs: Array.isArray(BOOT.auditLogs) ? BOOT.auditLogs : [],
    warroom: BOOT.warroom || null
  };

  function el(id) { return document.getElementById(id); }
  function pad2(n) { return n < 10 ? '0' + n : String(n); }
  function parseYmd(ymd) {
    var parts = String(ymd || '').split('-').map(Number);
    if (parts.length !== 3 || !parts[0] || !parts[1] || !parts[2]) {
      var now = new Date();
      return new Date(now.getFullYear(), now.getMonth(), now.getDate());
    }
    return new Date(parts[0], parts[1] - 1, parts[2]);
  }
  function formatYmd(d) { return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()); }
  function addDays(ymd, delta) { var d = parseYmd(ymd); d.setDate(d.getDate() + delta); return formatYmd(d); }
  function mondayOf(ymd) { var d = parseYmd(ymd); var day = d.getDay(); d.setDate(d.getDate() + (day === 0 ? -6 : 1 - day)); return formatYmd(d); }
  function weekdayLabel(ymd) { var names = ['日', '一', '二', '三', '四', '五', '六']; var d = parseYmd(ymd); return pad2(d.getMonth() + 1) + '/' + pad2(d.getDate()) + '（' + names[d.getDay()] + '）'; }
  function normalizeBody(raw) {
    return String(raw || '').replace(/\r\n|\r/g, '\n').split('\n').map(function (l) { return l.replace(/[ \t]+$/, ''); }).join('\n').replace(/\n{3,}/g, '\n\n').trim();
  }
  function showFeedback(kind, text) {
    var box = el('feedback-box');
    box.className = 'alert alert-' + kind;
    box.textContent = text;
    box.classList.remove('hidden');
    box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }
  function clearFeedback() { el('feedback-box').classList.add('hidden'); }
  function selectedTargets() {
    return Array.prototype.slice.call(document.querySelectorAll('input[name="target"]:checked')).map(function (i) { return i.value; });
  }
  function hasIgSelected() { return selectedTargets().some(function (v) { return v.endsWith(':ig'); }); }
  function isRoutineSelected() { var r = document.querySelector('input[name="is_routine"]:checked'); return r ? r.value === '1' : true; }
  function formatTargetLabel(chKey, platform) {
    var ch = CHANNELS_BY_KEY[chKey];
    var pKey = String(platform || '').toLowerCase();
    var pLbl = WARROOM_PLATFORM_LABELS[pKey] || pKey.toUpperCase();
    return (ch ? ch.name : chKey) + ' ' + pLbl;
  }
  function formatScheduledShort(iso) { return (!iso || iso.length < 16) ? (iso || '') : (iso.slice(0, 10) + ' ' + iso.slice(11, 16)); }
  function createStatusBadge(status) { var s = document.createElement('span'); s.className = 'badge st-' + status; s.textContent = STATUS_LABELS[status] || status; return s; }
  function isSafeHttpUrl(url) {
    if (typeof url !== 'string') return false;
    var trimmed = url.trim();
    return /^https?:\/\/[^\s]+$/i.test(trimmed);
  }
  function formatCount(val, nullLabel) {
    if (typeof val !== 'number' || !isFinite(val)) return nullLabel;
    return val.toLocaleString('en-US');
  }

  function apiPost(action, payload) {
    return fetch('api.php?action=' + encodeURIComponent(action), {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRF-Token': BOOT.csrfToken || '' },
      body: JSON.stringify(payload || {})
    }).then(function (r) { return r.json().then(function (body) { return { ok: r.ok, status: r.status, body: body }; }); });
  }

  function applyWarroomFilter() {
    var root = el('warroom-root');
    if (!root) return;
    var mode = state.warroomFilter || 'all';
    root.querySelectorAll('[data-warroom-filter]').forEach(function (btn) {
      var active = btn.getAttribute('data-warroom-filter') === mode;
      btn.classList.toggle('is-active', active);
      btn.setAttribute('aria-pressed', active ? 'true' : 'false');
    });
    var visibleTotal = 0;
    root.querySelectorAll('.warroom-group').forEach(function (grp) {
      var groupVisible = 0;
      grp.querySelectorAll('.warroom-card').forEach(function (card) {
        var g = card.getAttribute('data-group') || '';
        var attn = card.getAttribute('data-attention') === '1';
        var show = mode === 'all' || (mode === 'attention' ? attn : g === mode);
        card.classList.toggle('hidden', !show);
        if (show) { groupVisible++; visibleTotal++; }
      });
      grp.classList.toggle('hidden', groupVisible === 0);
    });
    var existingEmpty = root.querySelector('.warroom-filter-empty');
    if (visibleTotal === 0) {
      if (!existingEmpty) {
        var em = document.createElement('div');
        em.className = 'empty-state warroom-filter-empty';
        em.textContent = mode === 'attention' ? '目前沒有帳號異常或今日缺漏的頻道。' : '目前沒有符合篩選條件的頻道。';
        root.appendChild(em);
      }
    } else if (existingEmpty) {
      existingEmpty.remove();
    }
  }

  function renderWarroom() {
    var root = el('warroom-root');
    var data = state.warroom;
    if (!root || !data) return;
    root.textContent = '';

    var snapState = String(data.snapshot_state || 'missing');
    var staleReason = data.stale_reason || null;
    var genAt = typeof data.generated_at === 'string' ? data.generated_at : null;
    var sum = data.summary || {};
    var channels = Array.isArray(data.channels) ? data.channels : [];

    // Header
    var hd = document.createElement('div');
    hd.className = 'warroom-hd';
    var hdLeft = document.createElement('div');
    var h2 = document.createElement('h2');
    h2.textContent = '九家社群與為孩子禱告總覽';
    hdLeft.appendChild(h2);
    var sub = document.createElement('p');
    sub.className = 'hint warroom-sub';
    if (snapState === 'ok' && genAt) {
      sub.textContent = '快照更新時間：' + formatScheduledShort(genAt) + '（正常）';
    } else if (snapState === 'stale' && genAt) {
      sub.textContent = '快照更新時間：' + formatScheduledShort(genAt) + '（' + (staleReason === 'future' ? '時間異常' : '資料過期') + '）';
    } else if (snapState === 'invalid') {
      sub.textContent = '小秘快照格式異常，目前顯示預設 11 家清單與本平台即時排程統計';
    } else {
      sub.textContent = '尚未接入小秘快照，目前顯示本平台即時排程統計';
    }
    hdLeft.appendChild(sub);
    hd.appendChild(hdLeft);

    var actions = document.createElement('div');
    actions.className = 'warroom-actions';
    var btnRef = document.createElement('button');
    btnRef.type = 'button';
    btnRef.className = 'btn btn-secondary btn-sm';
    btnRef.id = 'btn-warroom-refresh';
    btnRef.textContent = '重新整理';
    actions.appendChild(btnRef);
    hd.appendChild(actions);
    root.appendChild(hd);

    // Three-state snapshot banner
    if (snapState === 'missing' || snapState === 'invalid' || snapState === 'stale') {
      var banner = document.createElement('div');
      var strong = document.createElement('strong');
      if (snapState === 'missing') {
        banner.className = 'alert alert-info';
        banner.setAttribute('role', 'status');
        strong.textContent = '尚未接入小秘快照（waiting／missing）：';
        banner.appendChild(strong);
        banner.appendChild(document.createTextNode('目前先顯示本平台 SQLite 即時排程與待核可統計；尚未接入之外部指標標示為「—」或「未接入」，不以 0 替代。'));
      } else if (snapState === 'invalid') {
        banner.className = 'alert alert-danger';
        banner.setAttribute('role', 'alert');
        strong.textContent = '快照資料格式異常（invalid）：';
        banner.appendChild(strong);
        banner.appendChild(document.createTextNode('請檢查快照 JSON 格式與 schema_version（須為 social_warroom/v1）及 generated_at 時區格式。本平台排程與核可功能不受影響。'));
      } else {
        banner.className = 'alert alert-warn';
        banner.setAttribute('role', 'alert');
        if (staleReason === 'future') {
          strong.textContent = '快照時間異常（stale）：';
          banner.appendChild(strong);
          banner.appendChild(document.createTextNode('快照 generated_at（' + (genAt || '') + '）超前目前時間超過 5 分鐘，請檢查快照產出端系統時鐘。'));
        } else {
          strong.textContent = '快照資料過期（stale）：';
          banner.appendChild(strong);
          banner.appendChild(document.createTextNode('快照最後更新時間（' + formatScheduledShort(genAt) + '）已超過 24 小時，以下外部指標可能非最新狀態，請小秘確認巡檢排程。'));
        }
      }
      root.appendChild(banner);
    }

    // KPI grid
    var kpiGrid = document.createElement('div');
    kpiGrid.className = 'warroom-kpi-grid';
    kpiGrid.setAttribute('aria-label', '社群戰情關鍵指標');

    function addKpiCard(label, valText, valClass, subText) {
      var card = document.createElement('div');
      card.className = 'kpi-card';
      var lbl = document.createElement('div');
      lbl.className = 'kpi-label';
      lbl.textContent = label;
      var val = document.createElement('div');
      val.className = 'kpi-value' + (valClass ? (' ' + valClass) : '');
      val.textContent = valText;
      var sb = document.createElement('div');
      sb.className = 'kpi-sub';
      sb.textContent = subText;
      card.appendChild(lbl);
      card.appendChild(val);
      card.appendChild(sb);
      kpiGrid.appendChild(card);
    }

    var assocTotal = Number(sum.association_total || 9);
    var assocPosted = Number(sum.association_posted_today || 0);
    var assocMissing = Number(sum.association_missing_today || 0);
    var missingNames = Array.isArray(sum.missing_today_channels) ? sum.missing_today_channels : [];
    if (sum.association_all_posted_today === true) {
      addKpiCard('今日九家發齊狀態', assocPosted + '／' + assocTotal + ' 已發齊', 'kpi-ok', '協會九家今日皆已確認發文');
    } else if (sum.association_all_posted_today === false) {
      addKpiCard('今日九家發齊狀態', '尚缺 ' + assocMissing + ' 家', 'kpi-danger', '缺漏：' + missingNames.join('、'));
    } else {
      var unknownSub = '待接入每日補漏巡檢快照';
      if (assocPosted > 0) {
        unknownSub = '已確認 ' + assocPosted + '／' + assocTotal + '，其餘未知';
      } else if (snapState === 'stale') {
        unknownSub = '快照已過期，今日發文狀態未知';
      } else if (snapState === 'ok' && sum.today_snapshot_valid === false) {
        unknownSub = '快照為跨日前一日資料，待今日巡檢更新';
      }
      addKpiCard('今日九家發齊狀態', '未巡檢／未知', 'kpi-muted', unknownSub);
    }

    addKpiCard(
      '本平台排程／待核可（即時）',
      Number(sum.platform_scheduled_posts || 0) + ' ／ ' + Number(sum.platform_pending_approval_posts || 0),
      '',
      '草稿 ' + Number(sum.platform_draft_posts || 0) + ' 則・失敗 ' + Number(sum.platform_failed_posts || 0) + ' 則'
    );

    var stCounts = sum.status_counts || {};
    var attnCount = Number(sum.attention_channels_count || 0);
    var okCount = Number(stCounts.ok || 0);
    var unkCount = Number(stCounts.unknown || 0);
    var statusTitle = '帳號狀態巡檢（' + Number(sum.total_channels || channels.length) + ' 家）';
    if (attnCount > 0) {
      addKpiCard(statusTitle, attnCount + ' 家待處理', 'kpi-danger', '正常 ' + okCount + '・未知 ' + unkCount);
    } else if (unkCount > 0) {
      addKpiCard(statusTitle, '正常 ' + okCount + '・未知 ' + unkCount, 'kpi-muted', '尚未回報之帳號維持標示「未知」');
    } else {
      addKpiCard(statusTitle, okCount + ' 家全數正常', 'kpi-ok', '無權杖到期或認證異常');
    }

    var dmTotal = typeof sum.unread_dm_total === 'number' ? sum.unread_dm_total : null;
    var cmTotal = typeof sum.unread_comment_total === 'number' ? sum.unread_comment_total : null;
    var dmKnown = Number(sum.unread_dm_known_channels || 0);
    var cmKnown = Number(sum.unread_comment_known_channels || 0);
    addKpiCard(
      '待回私訊／留言',
      formatCount(dmTotal, '未接入') + ' ／ ' + formatCount(cmTotal, '未接入'),
      (dmTotal === null && cmTotal === null) ? 'kpi-muted' : '',
      (dmKnown === 0 && cmKnown === 0) ? 'Messenger／IG 未接入時不顯示假 0' : ('已回報家數：私訊 ' + dmKnown + '・留言 ' + cmKnown)
    );
    root.appendChild(kpiGrid);

    // Optional weekly overall summary
    if (typeof data.weekly_summary === 'string' && data.weekly_summary.trim() !== '') {
      var sumBox = document.createElement('div');
      sumBox.className = 'warroom-summary-box';
      var sumHd = document.createElement('div');
      sumHd.className = 'warroom-summary-hd';
      var sumStrong = document.createElement('strong');
      sumStrong.textContent = '本週整體觀察摘要';
      sumHd.appendChild(sumStrong);
      if (typeof data.week_label === 'string' && data.week_label.trim() !== '') {
        var wl = document.createElement('span');
        wl.className = 'badge st-scheduled';
        wl.textContent = data.week_label;
        sumHd.appendChild(wl);
      }
      var sumBody = document.createElement('p');
      sumBody.className = 'warroom-summary-body';
      sumBody.textContent = data.weekly_summary;
      sumBox.appendChild(sumHd);
      sumBox.appendChild(sumBody);
      root.appendChild(sumBox);
    }

    // Filter chips
    var filterBar = document.createElement('div');
    filterBar.className = 'warroom-filter-bar';
    filterBar.setAttribute('role', 'group');
    filterBar.setAttribute('aria-label', '總覽頻道篩選');
    [
      ['all', '全部（' + channels.length + '）'],
      ['association', '協會九家（' + assocTotal + '）'],
      ['pray4kids', '為孩子禱告（' + Number(sum.pray4kids_total || 0) + '）'],
      ['attention', '僅看異常或缺漏']
    ].forEach(function (pair) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'chip-btn';
      b.setAttribute('data-warroom-filter', pair[0]);
      b.textContent = pair[1];
      filterBar.appendChild(b);
    });
    root.appendChild(filterBar);

    // Channel groups
    var groups = [
      ['association', '協會九家社群'],
      ['pray4kids', '為孩子禱告專頁'],
      ['other', '其他社群頻道']
    ];
    groups.forEach(function (gPair) {
      var gKey = gPair[0];
      var gLabel = gPair[1];
      var gList = channels.filter(function (c) { return (c.group || 'other') === gKey; });
      if (!gList.length) return;

      var grp = document.createElement('div');
      grp.className = 'warroom-group';
      grp.setAttribute('data-warroom-group', gKey);

      var gt = document.createElement('h3');
      gt.className = 'warroom-group-title';
      gt.textContent = gLabel + '（' + gList.length + '）';
      grp.appendChild(gt);

      var grid = document.createElement('div');
      grid.className = 'warroom-grid';

      gList.forEach(function (ch) {
        var st = String(ch.status || 'unknown');
        var miss = ch.missing_today;
        var hasAttn = (st === 'token_expiring' || st === 'auth_failed' || st === 'error' || miss === true);

        var card = document.createElement('article');
        card.className = 'warroom-card' + (hasAttn ? ' is-attention' : '');
        card.setAttribute('data-channel-id', String(ch.id || ''));
        card.setAttribute('data-group', gKey);
        card.setAttribute('data-attention', hasAttn ? '1' : '0');

        // Card header
        var cHd = document.createElement('div');
        cHd.className = 'warroom-card-hd';
        var titleWrap = document.createElement('div');
        titleWrap.className = 'warroom-card-title-wrap';
        var pTag = document.createElement('span');
        pTag.className = 'warroom-plat-tag';
        pTag.textContent = WARROOM_PLATFORM_LABELS[ch.platform] || String(ch.platform || '').toUpperCase();
        var cName = document.createElement('h4');
        cName.className = 'warroom-card-name';
        cName.textContent = ch.name || ch.id || '';
        titleWrap.appendChild(pTag);
        titleWrap.appendChild(cName);
        cHd.appendChild(titleWrap);

        var stBadge = document.createElement('span');
        stBadge.className = 'badge st-wr-' + st;
        stBadge.textContent = WARROOM_STATUS_LABELS[st] || '未知';
        cHd.appendChild(stBadge);
        card.appendChild(cHd);

        // Owner & today missing status
        var ownerRow = document.createElement('div');
        ownerRow.className = 'warroom-card-owner';
        var ownerSpan = document.createElement('span');
        ownerSpan.textContent = '負責人：' + (ch.owner || '未指定');
        ownerRow.appendChild(ownerSpan);

        var missBadge = document.createElement('span');
        if (miss === false) {
          missBadge.className = 'badge st-miss-no';
          missBadge.textContent = '今日已發';
        } else if (miss === true) {
          missBadge.className = 'badge st-miss-yes';
          missBadge.textContent = '今日缺漏';
        } else {
          missBadge.className = 'badge st-miss-unknown';
          missBadge.textContent = '今日未巡檢';
        }
        ownerRow.appendChild(missBadge);
        card.appendChild(ownerRow);

        if (typeof ch.status_note === 'string' && ch.status_note.trim() !== '') {
          var sNote = document.createElement('div');
          sNote.className = 'warroom-status-note';
          sNote.textContent = ch.status_note;
          card.appendChild(sNote);
        }

        // Last post
        var lp = document.createElement('div');
        lp.className = 'warroom-last-post';
        var lpLbl = document.createElement('span');
        lpLbl.className = 'warroom-lbl';
        lpLbl.textContent = '最近貼文：';
        var lpTime = document.createElement('span');
        lpTime.textContent = ch.last_post_at ? formatScheduledShort(ch.last_post_at) : '—';
        lp.appendChild(lpLbl);
        lp.appendChild(lpTime);
        if (isSafeHttpUrl(ch.last_post_url)) {
          var lpA = document.createElement('a');
          lpA.href = ch.last_post_url.trim();
          lpA.target = '_blank';
          lpA.rel = 'noopener noreferrer';
          lpA.className = 'warroom-post-link';
          lpA.textContent = '查看貼文';
          lp.appendChild(lpA);
        }
        if (typeof ch.last_post_title === 'string' && ch.last_post_title.trim() !== '') {
          var lpT = document.createElement('div');
          lpT.className = 'warroom-last-title';
          lpT.textContent = ch.last_post_title;
          lp.appendChild(lpT);
        }
        card.appendChild(lp);

        // Metrics 2x2
        var dl = document.createElement('dl');
        dl.className = 'warroom-metrics';
        function addMetric(term, ddBuilder) {
          var m = document.createElement('div');
          m.className = 'warroom-metric';
          var dt = document.createElement('dt');
          dt.textContent = term;
          var dd = document.createElement('dd');
          ddBuilder(dd);
          m.appendChild(dt);
          m.appendChild(dd);
          dl.appendChild(m);
        }

        addMetric('排程／待核可', function (dd) {
          dd.textContent = formatCount(ch.scheduled_count, '—') + ' ／ ' + formatCount(ch.pending_approval_count, '—');
        });
        addMetric('追蹤數', function (dd) {
          dd.textContent = formatCount(ch.followers, '未接入');
        });
        addMetric('近 7 日互動', function (dd) {
          if (typeof ch.engagement_7d !== 'number') {
            dd.textContent = '未接入';
            return;
          }
          dd.appendChild(document.createTextNode(ch.engagement_7d.toLocaleString('en-US')));
          if (typeof ch.engagement_7d_delta_pct === 'number' && isFinite(ch.engagement_7d_delta_pct)) {
            var d = ch.engagement_7d_delta_pct;
            var dSpan = document.createElement('span');
            dSpan.className = 'warroom-delta' + (d > 0 ? ' is-up' : (d < 0 ? ' is-down' : ''));
            dSpan.textContent = (d > 0 ? '+' : '') + d.toFixed(1) + '%';
            dd.appendChild(dSpan);
          }
        });
        addMetric('待回私訊／留言', function (dd) {
          var hasDm = typeof ch.unread_dm_count === 'number';
          var hasCm = typeof ch.unread_comment_count === 'number';
          if (!hasDm && !hasCm) {
            dd.textContent = '未接入／未知';
          } else {
            dd.textContent = formatCount(ch.unread_dm_count, '未接入') + ' ／ ' + formatCount(ch.unread_comment_count, '未接入');
          }
        });
        card.appendChild(dl);

        // Weekly insight
        var ins = document.createElement('div');
        ins.className = 'warroom-insight';
        var insLbl = document.createElement('div');
        insLbl.className = 'warroom-insight-lbl';
        insLbl.textContent = '每週觀察與建議';
        var insP = document.createElement('p');
        if (typeof ch.weekly_insight === 'string' && ch.weekly_insight.trim() !== '') {
          insP.className = 'warroom-insight-text';
          insP.textContent = ch.weekly_insight;
        } else {
          insP.className = 'warroom-insight-text is-empty';
          insP.textContent = '待小秘每週審核更新';
        }
        ins.appendChild(insLbl);
        ins.appendChild(insP);
        card.appendChild(ins);

        grid.appendChild(card);
      });

      grp.appendChild(grid);
      root.appendChild(grp);
    });

    applyWarroomFilter();
  }

  function refreshWarroom() {
    var btn = el('btn-warroom-refresh');
    if (btn) btn.disabled = true;
    return fetch('api.php?action=warroom', { method: 'GET', credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.ok && data.warroom) {
          state.warroom = data.warroom;
          updateBadges();
          renderWarroom();
          showFeedback('ok', '社群總覽已更新。');
        } else {
          showFeedback('danger', (data && data.error) || '無法更新社群總覽。');
        }
      })
      .catch(function () { showFeedback('danger', '網路連線異常，無法更新社群總覽。'); })
      .finally(function () {
        var b = el('btn-warroom-refresh');
        if (b) b.disabled = false;
      });
  }

  function updateComposeUI() {
    document.querySelectorAll('.chk-pill input[name="target"]').forEach(function (inp) {
      inp.parentElement.classList.toggle('is-checked', inp.checked);
    });
    var routine = isRoutineSelected();
    el('card-routine').classList.toggle('is-selected', routine);
    el('card-nonroutine').classList.toggle('is-selected', !routine);
    el('routine-cat-wrap').classList.toggle('hidden', !routine);

    var igReq = hasIgSelected();
    el('img-req-mark').textContent = igReq ? '*（已勾選 IG 必填）' : '（選填，僅發 FB 可不附圖）';
    el('img-req-mark').className = igReq ? 'req' : '';

    var titleLen = Array.from(el('post-title').value.trim()).length;
    el('title-count').textContent = titleLen + '／60 字';
    el('title-count').className = titleLen > 60 ? 'text-danger' : '';

    var normBody = normalizeBody(el('post-body').value);
    var normIg = normalizeBody(el('ig-body').value);
    var effectiveIg = normIg || normBody;
    var igLen = Array.from(effectiveIg).length;
    el('char-count').textContent = '主文案 ' + Array.from(normBody).length + ' 字｜IG 有效文案 ' + igLen + '／2,200 字';
    el('char-count').className = ((igReq && igLen > 2200) || Array.from(normIg).length > 2200) ? 'text-danger' : '';

    var imgUrl = el('image-public-url').value.trim();
    var imgKey = el('image-object-key').value.trim();
    var hasImg = imgUrl !== '' && imgKey !== '';
    var linkUrl = el('post-link').value.trim();

    el('link-photo-hint').textContent = (linkUrl && hasImg)
      ? '已附圖片時，FB 將發相片貼文並把連結附於文末，不產生連結預覽卡（IG 忽略連結欄位）。'
      : (linkUrl ? '未附圖片時，FB 將發布連結預覽卡貼文；IG 不使用此欄位。' : '選填：若附圖則自動附於 FB 文末；未附圖則發 FB 連結預覽卡。');

    el('btn-clear-img').classList.toggle('hidden', !hasImg);
    el('upload-preview').classList.toggle('hidden', !hasImg);
    if (hasImg) {
      el('upload-name').textContent = imgKey;
      var thumb = el('upload-thumb');
      thumb.textContent = '';
      var tImg = document.createElement('img');
      tImg.src = imgUrl;
      tImg.alt = '已上傳圖片縮圖';
      thumb.appendChild(tImg);
    }

    var wasRejected = Boolean(state.editingPost && state.editingPost.was_rejected);
    var mainBtn = el('btn-submit-main');
    if (BOOT.user.role === 'approver') {
      mainBtn.textContent = '儲存並直接核可排程';
    } else if (routine && BOOT.user.can_self_approve_routine && !wasRejected) {
      mainBtn.textContent = '例行貼文自核並排程';
    } else {
      mainBtn.textContent = '送交' + (BOOT.approverDisplayName || '主管') + '核可';
    }

    var tgs = selectedTargets().map(function (v) { var p = v.split(':'); return formatTargetLabel(p[0], p[1]); });
    el('pv-pages').textContent = tgs.length ? tgs.join('・') : '尚未選擇粉專';
    el('pv-time').textContent = '預計 ' + (el('sched-date').value || '未定日期') + ' ' + (el('sched-time').value || '--:--') + ' 發布';

    var previewText = state.previewMode === 'ig' ? (effectiveIg || '（尚未輸入 IG 文案）') : (normBody || '（尚未輸入貼文文案）');
    if (state.previewMode === 'fb' && linkUrl && hasImg && previewText.indexOf(linkUrl) === -1) {
      previewText += '\n\n' + linkUrl;
    }
    el('pv-body').textContent = previewText;

    var pvImg = el('pv-img');
    pvImg.textContent = '';
    if (hasImg) {
      pvImg.className = 'phone-img has-img';
      var pImg = document.createElement('img');
      pImg.src = imgUrl;
      pImg.alt = '貼文預覽圖片';
      pvImg.appendChild(pImg);
    } else {
      pvImg.className = 'phone-img';
      pvImg.textContent = state.previewMode === 'ig'
        ? '尚未附圖（Instagram 貼文必填 .jpg 圖片）'
        : (linkUrl ? '連結預覽卡：' + linkUrl : '未附圖片（純文字僅支援 FB）');
    }
  }

  function updateBadges() {
    var wrCnt = el('cnt-warroom');
    if (wrCnt && state.warroom && Array.isArray(state.warroom.channels)) {
      wrCnt.textContent = String(state.warroom.channels.length);
    }
    el('cnt-cal').textContent = String(state.posts.length);
    el('cnt-pending').textContent = String(state.posts.filter(function (p) { return p.status === 'pending_approval'; }).length);
  }

  var TAB_NAMES = ['warroom', 'compose', 'calendar', 'approval'];

  function switchTab(tab) {
    state.tab = tab;
    TAB_NAMES.forEach(function (name) {
      var active = name === tab;
      var btn = el('tab-' + name);
      if (btn) {
        btn.setAttribute('aria-selected', active ? 'true' : 'false');
        btn.setAttribute('tabindex', active ? '0' : '-1');
      }
      var panel = el('view-' + name);
      if (panel) panel.classList.toggle('hidden', !active);
    });
    if (tab === 'calendar') renderCalendar();
    else if (tab === 'approval') { renderApprovalQueue(); renderAuditLogs(); }
    else if (tab === 'warroom') applyWarroomFilter();
  }

  function resetFormToNew() {
    state.editingPost = null;
    el('post-id').value = '';
    el('post-updated-at').value = '';
    el('form-heading').textContent = '建立新貼文';
    el('btn-new-post').classList.add('hidden');
    el('edit-status-banner').classList.add('hidden');
    el('post-title').value = '';
    el('post-body').value = '';
    el('ig-body').value = '';
    el('ig-override-box').open = false;
    el('post-link').value = '';
    el('image-object-key').value = '';
    el('image-public-url').value = '';
    el('post-image').value = '';
    el('upload-status').classList.add('hidden');
    el('sched-date').value = BOOT.defaultDate || '';
    el('sched-time').value = BOOT.defaultTime || '19:00';
    var rRoutine = document.querySelector('input[name="is_routine"][value="1"]');
    if (rRoutine) rRoutine.checked = true;
    if (el('routine-cat').options.length > 0) el('routine-cat').selectedIndex = 0;
    document.querySelectorAll('input[name="target"]').forEach(function (inp, idx) {
      inp.checked = (idx === 0 && inp.value.endsWith(':fb'));
    });
    el('btn-save-draft').textContent = '儲存草稿';
    el('btn-save-draft').disabled = !BOOT.user.can_write;
    el('btn-submit-main').disabled = !BOOT.user.can_write;
    updateComposeUI();
  }

  function loadPostIntoEditor(post) {
    state.editingPost = post;
    el('post-id').value = String(post.id);
    el('post-updated-at').value = post.updated_at || '';
    el('form-heading').textContent = '編輯貼文 #' + post.id;
    el('btn-new-post').classList.remove('hidden');

    var banner = el('edit-status-banner');
    var locked = LOCKED_STATUSES.indexOf(post.status) !== -1;
    var extra = post.rejected_reason ? ('｜退回原因：' + post.rejected_reason) : '';
    if (post.was_rejected && !locked && post.status === 'draft') {
      extra += '｜此篇曾被退回，須由主管核可';
    }
    if (locked) {
      banner.textContent = '此貼文狀態為「' + (STATUS_LABELS[post.status] || post.status) + '」，已鎖定禁止修改內容或排程時間。';
    } else if (post.status === 'scheduled') {
      banner.textContent = '提醒：此貼文已核可排程。若修改任一實質內容，儲存後將強制退回「草稿」並寫入 edit_after_approve 稽核紀錄。';
    } else {
      banner.textContent = '目前狀態：' + (STATUS_LABELS[post.status] || post.status) + '（建立者：' + post.created_by + '）' + extra;
    }
    banner.classList.remove('hidden');

    el('post-title').value = post.title || '';
    el('post-body').value = post.body || '';
    el('ig-body').value = post.ig_body_override || '';
    el('ig-override-box').open = Boolean(post.ig_body_override);
    el('post-link').value = post.link_url || '';
    el('image-object-key').value = post.image_object_key || '';
    el('image-public-url').value = post.image_public_url || '';
    el('post-image').value = '';

    var rInput = document.querySelector('input[name="is_routine"][value="' + (post.is_routine ? '1' : '0') + '"]');
    if (rInput) rInput.checked = true;
    if (post.routine_category) el('routine-cat').value = post.routine_category;

    var iso = String(post.scheduled_at || '');
    if (iso.length >= 16) {
      el('sched-date').value = iso.slice(0, 10);
      el('sched-time').value = iso.slice(11, 16);
    }
    var targetSet = {};
    (post.targets || []).forEach(function (t) { targetSet[t.channel_key + ':' + t.platform] = true; });
    document.querySelectorAll('input[name="target"]').forEach(function (inp) { inp.checked = Boolean(targetSet[inp.value]); });

    el('btn-save-draft').textContent = '儲存更新';
    el('btn-save-draft').disabled = !BOOT.user.can_write || locked;
    el('btn-submit-main').disabled = !BOOT.user.can_write || locked;
    updateComposeUI();
    clearFeedback();
    switchTab('compose');
  }

  function filteredPosts() {
    return state.posts.filter(function (p) {
      if (state.filterStatus !== 'all' && p.status !== state.filterStatus) return false;
      if (state.filterChannel !== 'all') {
        if (!(p.targets || []).some(function (t) { return t.channel_key === state.filterChannel; })) return false;
      }
      return true;
    });
  }

  function renderCalendar() {
    var container = el('calendar-container');
    container.textContent = '';
    el('cal-mode-month').setAttribute('aria-pressed', state.calMode === 'month' ? 'true' : 'false');
    el('cal-mode-week').setAttribute('aria-pressed', state.calMode === 'week' ? 'true' : 'false');
    el('cal-mode-list').setAttribute('aria-pressed', state.calMode === 'list' ? 'true' : 'false');
    el('cal-week-nav').classList.toggle('hidden', state.calMode === 'list');
    var isMonth = state.calMode === 'month';
    el('btn-prev-week').textContent = isMonth ? '上個月' : '上一週';
    el('btn-this-week').textContent = isMonth ? '本月' : '本週';
    el('btn-next-week').textContent = isMonth ? '下個月' : '下一週';

    var list = filteredPosts();
    if (state.calMode === 'list') {
      el('cal-heading').textContent = '發文清單（共 ' + list.length + ' 筆）';
      if (!list.length) {
        var empty = document.createElement('div');
        empty.className = 'empty-state';
        empty.textContent = '目前沒有符合條件的貼文。';
        container.appendChild(empty);
        return;
      }
      var wrap = document.createElement('div');
      wrap.className = 'post-list';
      list.forEach(function (p) {
        var card = document.createElement('article');
        card.className = 'post-card';
        var hd = document.createElement('div');
        hd.className = 'post-card-hd';
        var ttl = document.createElement('span');
        ttl.className = 'post-card-title';
        ttl.textContent = '#' + p.id + ' ' + p.title;
        hd.appendChild(ttl);
        hd.appendChild(createStatusBadge(p.status));
        card.appendChild(hd);

        var meta = document.createElement('div');
        meta.className = 'post-card-meta';
        var targetsText = (p.targets || []).map(function (t) { return formatTargetLabel(t.channel_key, t.platform); }).join('、');
        ['排程：' + formatScheduledShort(p.scheduled_at), '粉專：' + (targetsText || '無'), '建立：' + p.created_by].forEach(function (txt) {
          var s = document.createElement('span'); s.textContent = txt; meta.appendChild(s);
        });
        card.appendChild(meta);

        var btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'btn btn-secondary btn-sm';
        btn.textContent = LOCKED_STATUSES.indexOf(p.status) !== -1 ? '檢視內容' : '載入編輯';
        btn.addEventListener('click', function () { loadPostIntoEditor(p); });
        card.appendChild(btn);
        wrap.appendChild(card);
      });
      container.appendChild(wrap);
      return;
    }

    if (state.calMode === 'month') {
      renderMonth(container, list);
      return;
    }

    // Weekly 7-day grid (stacks cleanly to 1 column on mobile)
    var weekEnd = addDays(state.weekStart, 6);
    el('cal-heading').textContent = '發文日曆（週檢視）';
    el('cal-range-label').textContent = state.weekStart + ' ～ ' + weekEnd;
    var grid = document.createElement('div');
    grid.className = 'cal-grid';
    for (var i = 0; i < 7; i++) {
      var dayKey = addDays(state.weekStart, i);
      var col = document.createElement('div');
      col.className = 'cal-day' + (dayKey === BOOT.today ? ' is-today' : '');
      var hdDay = document.createElement('div');
      hdDay.className = 'cal-date';
      hdDay.textContent = weekdayLabel(dayKey) + (dayKey === BOOT.today ? ' 今天' : '');
      col.appendChild(hdDay);

      var dayPosts = list.filter(function (p) { return String(p.scheduled_at || '').slice(0, 10) === dayKey; });
      if (!dayPosts.length) {
        var none = document.createElement('div');
        none.className = 'cal-item-meta';
        none.textContent = '無排程貼文';
        col.appendChild(none);
      } else {
        dayPosts.forEach(function (p) {
          var item = document.createElement('button');
          item.type = 'button';
          item.className = 'cal-item';
          item.addEventListener('click', function () { loadPostIntoEditor(p); });
          var top = document.createElement('div');
          top.className = 'cal-item-top';
          var tm = document.createElement('span');
          tm.className = 'cal-item-time';
          tm.textContent = String(p.scheduled_at || '').slice(11, 16);
          top.appendChild(tm);
          top.appendChild(createStatusBadge(p.status));
          item.appendChild(top);
          var ttl = document.createElement('div');
          ttl.className = 'cal-item-title';
          ttl.textContent = p.title;
          item.appendChild(ttl);
          var meta = document.createElement('div');
          meta.className = 'cal-item-meta';
          meta.textContent = (p.targets || []).map(function (t) { return formatTargetLabel(t.channel_key, t.platform); }).join('・');
          item.appendChild(meta);
          col.appendChild(item);
        });
      }
      grid.appendChild(col);
    }
    container.appendChild(grid);
  }

  // Month grid: Monday-first 7 columns at every width; on phones cells show only date + count.
  function renderMonth(container, list) {
    var MAX_ITEMS = 3;
    var byDay = CAL.groupPostsByDay(list);
    var label = CAL.monthLabel(state.monthStart);
    el('cal-heading').textContent = '發文日曆（月檢視）';
    el('cal-range-label').textContent = label;

    var grid = document.createElement('div');
    grid.className = 'cal-month';
    grid.setAttribute('role', 'group');
    grid.setAttribute('aria-label', label + '發文月曆');

    ['一', '二', '三', '四', '五', '六', '日'].forEach(function (n) {
      var wd = document.createElement('div');
      wd.className = 'cal-mweekday';
      wd.setAttribute('aria-hidden', 'true');
      wd.textContent = n;
      grid.appendChild(wd);
    });

    CAL.buildMonthGrid(state.monthStart).forEach(function (week) {
      week.forEach(function (day) {
        var posts = byDay[day.ymd] || [];
        var cell = document.createElement('div');
        cell.className = 'cal-mcell' + (day.inMonth ? '' : ' is-out') + (day.ymd === BOOT.today ? ' is-today' : '');

        var dayBtn = document.createElement('button');
        dayBtn.type = 'button';
        dayBtn.className = 'cal-mday';
        var d = parseYmd(day.ymd);
        dayBtn.setAttribute('aria-label', (d.getMonth() + 1) + ' 月 ' + d.getDate() + ' 日' +
          (day.ymd === BOOT.today ? '（今天）' : '') + '，' + posts.length + ' 則貼文，切換到該週');
        var num = document.createElement('span');
        num.className = 'cal-mnum';
        num.textContent = String(d.getDate());
        dayBtn.appendChild(num);
        if (posts.length) {
          var cnt = document.createElement('span');
          cnt.className = 'cal-mcount';
          cnt.textContent = posts.length + ' 則';
          dayBtn.appendChild(cnt);
        }
        dayBtn.addEventListener('click', function () {
          state.calMode = 'week';
          state.weekStart = mondayOf(day.ymd);
          renderCalendar();
        });
        cell.appendChild(dayBtn);

        posts.slice(0, MAX_ITEMS).forEach(function (p) {
          var item = document.createElement('button');
          item.type = 'button';
          item.className = 'cal-mitem st-' + p.status;
          item.title = (STATUS_LABELS[p.status] || p.status) + '：' + p.title;
          item.textContent = String(p.scheduled_at || '').slice(11, 16) + ' ' + p.title;
          item.addEventListener('click', function () { loadPostIntoEditor(p); });
          cell.appendChild(item);
        });
        if (posts.length > MAX_ITEMS) {
          var more = document.createElement('span');
          more.className = 'cal-mmore';
          more.textContent = '另有 ' + (posts.length - MAX_ITEMS) + ' 則';
          cell.appendChild(more);
        }

        grid.appendChild(cell);
      });
    });

    container.appendChild(grid);
  }

  var QUEUE_SECTION_META = {
    pending: {
      title: '待核可',
      subtitle: '非例行貼文等待' + (BOOT.approverDisplayName || '主管') + '核可或退回',
      emptyText: '目前沒有待核可貼文。',
      cls: 'is-pending'
    },
    failed: {
      title: '失敗待處理',
      subtitle: '發布異常或部分失敗，可查看失敗原因並僅重試失敗目標',
      emptyText: '目前沒有失敗待處理的貼文。',
      cls: 'is-failed'
    },
    scheduled: {
      title: '已核可排程',
      subtitle: '已核可等待排程時間自動發布，可調整時間或取消排程',
      emptyText: '目前沒有已核可排程貼文。',
      cls: 'is-scheduled'
    }
  };

  function getApprovalGroups() {
    if (APPR) return APPR.partitionApprovalQueue(state.posts);
    var pending = [], failed = [], scheduled = [];
    (state.posts || []).forEach(function (p) {
      if (p.status === 'pending_approval') pending.push(p);
      else if (p.status === 'failed' || p.status === 'partial_failed') failed.push(p);
      else if (p.status === 'scheduled') scheduled.push(p);
    });
    return { pending: pending, failed: failed, scheduled: scheduled, total: pending.length + failed.length + scheduled.length };
  }

  function clearDeepLinkNotice() {
    var box = el('approval-deeplink-notice');
    if (!box) return;
    box.textContent = '';
    box.classList.add('hidden');
  }

  function showDeepLinkNotice(text, postForInspect) {
    var box = el('approval-deeplink-notice');
    if (!box) return;
    box.textContent = '';
    var msg = document.createElement('span');
    msg.className = 'deeplink-notice-text';
    msg.textContent = text;
    box.appendChild(msg);

    var btns = document.createElement('div');
    btns.className = 'deeplink-notice-actions';
    if (postForInspect) {
      var openBtn = document.createElement('button');
      openBtn.type = 'button';
      openBtn.className = 'btn btn-secondary btn-sm';
      openBtn.textContent = '檢視貼文 #' + postForInspect.id;
      openBtn.addEventListener('click', function () { loadPostIntoEditor(postForInspect); });
      btns.appendChild(openBtn);
    }
    var closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.className = 'btn btn-secondary btn-sm';
    closeBtn.textContent = '關閉提示';
    closeBtn.addEventListener('click', function () {
      state.highlightedPostId = null;
      clearDeepLinkNotice();
      renderApprovalQueue();
    });
    btns.appendChild(closeBtn);
    box.appendChild(btns);
    box.classList.remove('hidden');
  }

  function buildApprovalCard(p, isHighlighted) {
    var card = document.createElement('article');
    card.className = 'post-card' + (isHighlighted ? ' is-highlighted' : '');
    card.setAttribute('data-post-id', String(p.id));
    card.id = 'approval-post-' + p.id;
    if (isHighlighted) card.setAttribute('tabindex', '-1');

    var hd = document.createElement('div');
    hd.className = 'post-card-hd';
    var titleWrap = document.createElement('div');
    titleWrap.className = 'post-card-title-wrap';
    var title = document.createElement('span');
    title.className = 'post-card-title';
    title.textContent = '#' + p.id + ' ' + p.title;
    titleWrap.appendChild(title);
    if (isHighlighted) {
      var tag = document.createElement('span');
      tag.className = 'target-pill';
      tag.textContent = '指定檢視';
      titleWrap.appendChild(tag);
    }
    hd.appendChild(titleWrap);
    hd.appendChild(createStatusBadge(p.status));
    card.appendChild(hd);

    var meta = document.createElement('div');
    meta.className = 'post-card-meta';
    var targetsText = (p.targets || []).map(function (t) {
      var stLabel = APPR ? APPR.formatTargetStatus(t.target_status) : t.target_status;
      return formatTargetLabel(t.channel_key, t.platform) + '（' + stLabel + '）';
    }).join('、');
    var typeText = p.is_routine
      ? '類別：例行（' + (CATS_BY_KEY[p.routine_category] || p.routine_category || '未分類') + '）'
      : '類別：非例行';
    ['預定：' + formatScheduledShort(p.scheduled_at), typeText, '目標：' + targetsText, '建立：' + p.created_by].forEach(function (txt) {
      var s = document.createElement('span'); s.textContent = txt; meta.appendChild(s);
    });
    card.appendChild(meta);

    var bodyP = document.createElement('p');
    bodyP.className = 'post-card-body';
    bodyP.textContent = String(p.body || '');
    card.appendChild(bodyP);

    if (p.ig_body_override && String(p.ig_body_override).trim() !== '') {
      var igBox = document.createElement('div');
      igBox.className = 'approval-extra';
      var igLbl = document.createElement('div');
      igLbl.className = 'approval-extra-lbl';
      igLbl.textContent = 'IG 專用文案';
      var igText = document.createElement('p');
      igText.className = 'post-card-body';
      igText.textContent = String(p.ig_body_override);
      igBox.appendChild(igLbl);
      igBox.appendChild(igText);
      card.appendChild(igBox);
    }

    if (p.link_url && String(p.link_url).trim() !== '') {
      var linkVal = String(p.link_url).trim();
      var linkBox = document.createElement('div');
      linkBox.className = 'approval-link';
      var linkLbl = document.createElement('span');
      linkLbl.className = 'approval-extra-lbl';
      linkLbl.textContent = '連結：';
      linkBox.appendChild(linkLbl);
      if (/^https:\/\//i.test(linkVal)) {
        var a = document.createElement('a');
        a.href = linkVal;
        a.target = '_blank';
        a.rel = 'noopener noreferrer';
        a.textContent = linkVal;
        linkBox.appendChild(a);
      } else {
        var plainLink = document.createElement('span');
        plainLink.textContent = linkVal;
        linkBox.appendChild(plainLink);
      }
      card.appendChild(linkBox);
    }

    if (p.image_public_url && String(p.image_public_url).trim() !== '') {
      var imgWrap = document.createElement('div');
      imgWrap.className = 'approval-media';
      var img = document.createElement('img');
      img.className = 'approval-thumb';
      img.src = String(p.image_public_url).trim();
      img.alt = '貼文 #' + p.id + ' 配圖預覽';
      img.loading = 'lazy';
      imgWrap.appendChild(img);
      card.appendChild(imgWrap);
    }

    var publishedUrlTargets = (p.targets || []).filter(function (t) {
      return t.target_status === 'published' && isSafeHttpUrl(t.remote_post_url);
    });
    if (publishedUrlTargets.length) {
      var pubLinksBox = document.createElement('div');
      pubLinksBox.className = 'approval-link';
      var pubLbl = document.createElement('span');
      pubLbl.className = 'approval-extra-lbl';
      pubLbl.textContent = '已發布貼文網址：';
      pubLinksBox.appendChild(pubLbl);
      publishedUrlTargets.forEach(function (t, idx) {
        if (idx > 0) {
          pubLinksBox.appendChild(document.createTextNode(' ・ '));
        }
        var pa = document.createElement('a');
        pa.href = String(t.remote_post_url).trim();
        pa.target = '_blank';
        pa.rel = 'noopener noreferrer';
        pa.textContent = formatTargetLabel(t.channel_key, t.platform);
        pubLinksBox.appendChild(pa);
      });
      card.appendChild(pubLinksBox);
    }

    if (p.status === 'failed' || p.status === 'partial_failed') {
      var failedTargets = APPR ? APPR.extractFailedTargets(p) : [];
      var failBox = document.createElement('div');
      failBox.className = 'approval-fail-box';
      failBox.setAttribute('role', 'region');
      failBox.setAttribute('aria-label', '貼文 #' + p.id + ' 發布失敗原因');

      var failHd = document.createElement('div');
      failHd.className = 'approval-fail-hd';
      failHd.textContent = failedTargets.length
        ? ('發布失敗明細（共 ' + failedTargets.length + ' 個目標）')
        : '發布失敗明細';
      failBox.appendChild(failHd);

      if (!failedTargets.length) {
        var failFallback = document.createElement('p');
        failFallback.className = 'approval-fail-msg';
        failFallback.textContent = '此貼文標記為失敗，尚無目標錯誤明細，請檢視稽核紀錄或稍後重試。';
        failBox.appendChild(failFallback);
      } else {
        var failList = document.createElement('ul');
        failList.className = 'approval-fail-list';
        failedTargets.forEach(function (ft) {
          var li = document.createElement('li');
          li.className = 'approval-fail-item';

          var headRow = document.createElement('div');
          headRow.className = 'approval-fail-row';
          var tName = document.createElement('span');
          tName.className = 'approval-fail-target';
          tName.textContent = formatTargetLabel(ft.channel_key, ft.platform) + '（' + ft.status_label + '）';
          headRow.appendChild(tName);

          var metaBits = [];
          if (ft.error_code) metaBits.push('代碼：' + ft.error_code);
          if (ft.attempt_count > 0) metaBits.push('已嘗試 ' + ft.attempt_count + ' 次');
          if (metaBits.length) {
            var metaSpan = document.createElement('span');
            metaSpan.className = 'approval-fail-meta';
            metaSpan.textContent = metaBits.join(' ・ ');
            headRow.appendChild(metaSpan);
          }
          li.appendChild(headRow);

          var msgP = document.createElement('p');
          msgP.className = 'approval-fail-msg';
          msgP.textContent = ft.error_message || '未回傳具體錯誤訊息，請檢查權杖狀態或稽核紀錄。';
          li.appendChild(msgP);
          failList.appendChild(li);
        });
        failBox.appendChild(failList);
      }
      card.appendChild(failBox);
    }

    var actions = document.createElement('div');
    actions.className = 'btn-group';
    var reschedulePanel = null;

    if (p.status === 'pending_approval' && BOOT.user.can_approve_nonroutine) {
      var btnApp = document.createElement('button');
      btnApp.type = 'button';
      btnApp.className = 'btn btn-primary btn-sm';
      btnApp.textContent = '核可並排程';
      btnApp.addEventListener('click', function () {
        apiPost('approve_post', { id: p.id, expected_updated_at: p.updated_at }).then(function (r) {
          if (!r.ok || !r.body.ok) { showFeedback('danger', (r.body && r.body.error) || '核可失敗'); refreshData(); return; }
          showFeedback('ok', r.body.notice || '已核可並排程。');
          refreshData();
        });
      });
      actions.appendChild(btnApp);

      var rejInput = document.createElement('input');
      rejInput.type = 'text';
      rejInput.placeholder = '退回原因（退回必填）';
      rejInput.style.maxWidth = '240px';
      actions.appendChild(rejInput);

      var btnRej = document.createElement('button');
      btnRej.type = 'button';
      btnRej.className = 'btn btn-secondary btn-sm';
      btnRej.textContent = '退回草稿';
      btnRej.addEventListener('click', function () {
        apiPost('reject_post', { id: p.id, reason: rejInput.value, expected_updated_at: p.updated_at }).then(function (r) {
          if (!r.ok || !r.body.ok) { showFeedback('danger', (r.body && r.body.error) || '退回失敗'); refreshData(); return; }
          showFeedback('ok', r.body.notice || '已退回草稿。');
          refreshData();
        });
      });
      actions.appendChild(btnRej);
    }

    if (p.status === 'scheduled' && BOOT.user.can_write) {
      var reschedMode = APPR ? APPR.rescheduleModeForUser(BOOT.user, p) : 'forbidden';
      if (reschedMode !== 'forbidden') {
        var panelId = 'reschedule-panel-' + p.id;
        var btnResched = document.createElement('button');
        btnResched.type = 'button';
        btnResched.className = 'btn btn-secondary btn-sm';
        btnResched.textContent = '調整時間';
        btnResched.setAttribute('aria-expanded', 'false');
        btnResched.setAttribute('aria-controls', panelId);
        actions.appendChild(btnResched);

        reschedulePanel = document.createElement('div');
        reschedulePanel.id = panelId;
        reschedulePanel.className = 'reschedule-panel hidden';
        reschedulePanel.setAttribute('data-reschedule-post-id', String(p.id));

        var hintP = document.createElement('p');
        hintP.className = 'reschedule-hint' + (reschedMode === 'downgrade' ? ' is-warn' : '');
        hintP.textContent = reschedMode === 'downgrade'
          ? '提醒：此貼文由主管核可，編輯調整時間後將退回草稿，須重新送審。'
          : '直接更新預定發布時間，不會退回草稿。';
        reschedulePanel.appendChild(hintP);

        var split = APPR ? APPR.splitScheduledDateTime(p.scheduled_at) : { date: '', time: '' };
        var fieldsRow = document.createElement('div');
        fieldsRow.className = 'reschedule-fields';

        var dateField = document.createElement('label');
        dateField.className = 'reschedule-field';
        var dateLbl = document.createElement('span');
        dateLbl.textContent = '日期';
        var dateInp = document.createElement('input');
        dateInp.type = 'date';
        dateInp.value = split.date;
        dateInp.min = APPR ? APPR.todayInTimeZone(new Date(), BOOT.timezone) : (BOOT.today || '');
        dateInp.setAttribute('aria-label', '調整貼文 #' + p.id + ' 預定發布日期');
        dateField.appendChild(dateLbl);
        dateField.appendChild(dateInp);
        fieldsRow.appendChild(dateField);

        var timeField = document.createElement('label');
        timeField.className = 'reschedule-field';
        var timeLbl = document.createElement('span');
        timeLbl.textContent = '時間';
        var timeInp = document.createElement('input');
        timeInp.type = 'time';
        timeInp.value = split.time;
        timeInp.setAttribute('aria-label', '調整貼文 #' + p.id + ' 預定發布時間');
        timeField.appendChild(timeLbl);
        timeField.appendChild(timeInp);
        fieldsRow.appendChild(timeField);

        var reschedBtns = document.createElement('div');
        reschedBtns.className = 'reschedule-actions';
        var btnSaveTime = document.createElement('button');
        btnSaveTime.type = 'button';
        btnSaveTime.className = 'btn btn-primary btn-sm';
        btnSaveTime.textContent = '確認調整';
        var btnCloseTime = document.createElement('button');
        btnCloseTime.type = 'button';
        btnCloseTime.className = 'btn btn-secondary btn-sm';
        btnCloseTime.textContent = '取消';
        reschedBtns.appendChild(btnSaveTime);
        reschedBtns.appendChild(btnCloseTime);
        fieldsRow.appendChild(reschedBtns);
        reschedulePanel.appendChild(fieldsRow);

        var errP = document.createElement('p');
        errP.className = 'reschedule-err hidden';
        errP.setAttribute('role', 'alert');
        reschedulePanel.appendChild(errP);

        function closeReschedPanel() {
          reschedulePanel.classList.add('hidden');
          btnResched.setAttribute('aria-expanded', 'false');
          errP.textContent = '';
          errP.classList.add('hidden');
        }

        btnResched.addEventListener('click', function () {
          var isHidden = reschedulePanel.classList.contains('hidden');
          if (isHidden) {
            var cur = APPR ? APPR.splitScheduledDateTime(p.scheduled_at) : { date: '', time: '' };
            dateInp.min = APPR ? APPR.todayInTimeZone(new Date(), BOOT.timezone) : (BOOT.today || '');
            dateInp.value = cur.date;
            timeInp.value = cur.time;
            errP.textContent = '';
            errP.classList.add('hidden');
            reschedulePanel.classList.remove('hidden');
            btnResched.setAttribute('aria-expanded', 'true');
            dateInp.focus();
          } else {
            closeReschedPanel();
          }
        });

        btnCloseTime.addEventListener('click', closeReschedPanel);

        btnSaveTime.addEventListener('click', function () {
          var schedVal = APPR ? APPR.buildRescheduleValue(dateInp.value, timeInp.value) : (dateInp.value + ' ' + timeInp.value);
          if (!schedVal) {
            errP.textContent = '請選擇有效的預定發布日期與時間。';
            errP.classList.remove('hidden');
            return;
          }
          if (APPR && !APPR.isRescheduleTimeFuture(schedVal, new Date(), BOOT.timezone)) {
            errP.textContent = '預定發布時間不可早於或等於現在，請選擇未來的日期與時間。';
            errP.classList.remove('hidden');
            return;
          }
          var orig = APPR ? APPR.splitScheduledDateTime(p.scheduled_at) : { date: '', time: '' };
          if (orig.date && orig.time && schedVal === (orig.date + ' ' + orig.time)) {
            errP.textContent = '排程時間未變更，請選擇新的日期或時間。';
            errP.classList.remove('hidden');
            return;
          }
          errP.textContent = '';
          errP.classList.add('hidden');
          btnSaveTime.disabled = true;
          apiPost('reschedule_post', {
            id: p.id,
            scheduled_at: schedVal,
            expected_updated_at: p.updated_at
          }).then(function (r) {
            btnSaveTime.disabled = false;
            if (!r.ok || !r.body.ok) {
              var errMsg = (r.body && r.body.error) || '調整排程時間失敗';
              if (r.status === 400) {
                errP.textContent = errMsg;
                errP.classList.remove('hidden');
                return;
              }
              showFeedback('danger', errMsg);
              refreshData();
              return;
            }
            showFeedback('ok', r.body.notice || '已更新排程時間。');
            refreshData();
          }).catch(function () {
            btnSaveTime.disabled = false;
            showFeedback('danger', '網路連線異常，請稍後再試。');
          });
        });
      }

      var btnCancel = document.createElement('button');
      btnCancel.type = 'button';
      btnCancel.className = 'btn btn-secondary btn-sm';
      btnCancel.textContent = '取消排程';
      btnCancel.addEventListener('click', function () {
        if (!window.confirm('確定取消貼文 #' + p.id + ' 的排程？未被引用的圖片也會一併清理。')) return;
        apiPost('cancel_post', { id: p.id, expected_updated_at: p.updated_at }).then(function (r) {
          if (!r.ok || !r.body.ok) { showFeedback('danger', (r.body && r.body.error) || '取消失敗'); refreshData(); return; }
          showFeedback('ok', r.body.notice || '已取消排程。');
          refreshData();
        });
      });
      actions.appendChild(btnCancel);
    }

    if ((p.status === 'partial_failed' || p.status === 'failed') && BOOT.user.can_write) {
      var btnRetry = document.createElement('button');
      btnRetry.type = 'button';
      btnRetry.className = 'btn btn-primary btn-sm';
      btnRetry.textContent = '僅重試失敗目標';
      btnRetry.addEventListener('click', function () {
        apiPost('retry_post', { id: p.id, expected_updated_at: p.updated_at }).then(function (r) {
          if (!r.ok || !r.body.ok) { showFeedback('danger', (r.body && r.body.error) || '重試失敗'); refreshData(); return; }
          showFeedback('ok', r.body.notice || '已重新排入佇列。');
          refreshData();
        });
      });
      actions.appendChild(btnRetry);
    }

    var isLockedCard = LOCKED_STATUSES.indexOf(p.status) !== -1;
    var btnInspect = document.createElement('button');
    btnInspect.type = 'button';
    btnInspect.className = 'btn btn-secondary btn-sm';
    btnInspect.textContent = (isLockedCard || !BOOT.user.can_write) ? '檢視內容' : '載入編輯';
    btnInspect.addEventListener('click', function () { loadPostIntoEditor(p); });
    actions.appendChild(btnInspect);

    if (actions.childNodes.length) card.appendChild(actions);
    if (reschedulePanel) card.appendChild(reschedulePanel);
    return card;
  }

  function renderApprovalQueue() {
    var box = el('approval-queue');
    box.textContent = '';
    var groups = getApprovalGroups();
    if (!groups.total) {
      var empty = document.createElement('div');
      empty.className = 'empty-state';
      empty.textContent = '目前沒有待核可、已排程或失敗待重試的貼文。';
      box.appendChild(empty);
      return;
    }

    // Queue summary & quick filter pills
    var filterBar = document.createElement('div');
    filterBar.className = 'queue-filter-bar';
    filterBar.setAttribute('role', 'group');
    filterBar.setAttribute('aria-label', '待核可與排程分區篩選');
    [
      { key: 'all', label: '全部', count: groups.total, tone: 'all' },
      { key: 'pending', label: '待核可', count: groups.pending.length, tone: 'pending' },
      { key: 'failed', label: '失敗待處理', count: groups.failed.length, tone: 'failed' },
      { key: 'scheduled', label: '已核可排程', count: groups.scheduled.length, tone: 'scheduled' }
    ].forEach(function (item) {
      var btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'queue-filter-pill tone-' + item.tone + (item.count > 0 ? ' has-items' : '');
      btn.setAttribute('data-queue-filter', item.key);
      btn.setAttribute('aria-pressed', state.queueFilter === item.key ? 'true' : 'false');
      var lbl = document.createElement('span');
      lbl.textContent = item.label;
      var cnt = document.createElement('span');
      cnt.className = 'queue-pill-count';
      cnt.textContent = String(item.count);
      btn.appendChild(lbl);
      btn.appendChild(cnt);
      btn.addEventListener('click', function () {
        state.queueFilter = item.key;
        if (item.key === 'scheduled') state.scheduledOpen = true;
        renderApprovalQueue();
      });
      filterBar.appendChild(btn);
    });
    box.appendChild(filterBar);

    var targetGroup = APPR ? APPR.findPostGroup(groups, state.highlightedPostId) : null;
    var sections = APPR ? APPR.visibleSectionsForFilter(state.queueFilter) : ['pending', 'failed', 'scheduled'];
    var singleSectionMode = state.queueFilter !== 'all';

    sections.forEach(function (secKey) {
      var list = groups[secKey] || [];
      var meta = QUEUE_SECTION_META[secKey];
      // In 'all' mode, hide empty pending/failed sections to keep view focused; always show when filtered directly.
      if (!list.length && !singleSectionMode) return;

      if (secKey === 'scheduled' && !singleSectionMode) {
        var isOpen = state.scheduledOpen !== null
          ? Boolean(state.scheduledOpen)
          : (APPR ? APPR.defaultScheduledOpen(groups, targetGroup) : false);

        var details = document.createElement('details');
        details.className = 'approval-section approval-collapsible ' + meta.cls;
        details.setAttribute('data-approval-section', secKey);
        details.open = isOpen;

        var summary = document.createElement('summary');
        summary.className = 'approval-section-hd';
        var left = document.createElement('div');
        left.className = 'approval-section-left';
        var titleSpan = document.createElement('span');
        titleSpan.className = 'approval-section-title';
        titleSpan.textContent = meta.title;
        var countSpan = document.createElement('span');
        countSpan.className = 'approval-section-count';
        countSpan.textContent = list.length + ' 筆';
        left.appendChild(titleSpan);
        left.appendChild(countSpan);
        summary.appendChild(left);

        var hintSpan = document.createElement('span');
        hintSpan.className = 'approval-toggle-hint';
        hintSpan.textContent = isOpen ? '點擊收合' : '點擊展開';
        summary.appendChild(hintSpan);
        details.appendChild(summary);

        details.addEventListener('toggle', function () {
          state.scheduledOpen = details.open;
          hintSpan.textContent = details.open ? '點擊收合' : '點擊展開';
        });

        var sub = document.createElement('p');
        sub.className = 'approval-section-sub';
        sub.textContent = meta.subtitle;
        details.appendChild(sub);

        var cardsWrap = document.createElement('div');
        cardsWrap.className = 'post-list';
        list.forEach(function (p) {
          cardsWrap.appendChild(buildApprovalCard(p, Number(p.id) === Number(state.highlightedPostId)));
        });
        details.appendChild(cardsWrap);
        box.appendChild(details);
        return;
      }

      var sec = document.createElement('section');
      sec.className = 'approval-section ' + meta.cls;
      sec.setAttribute('data-approval-section', secKey);
      sec.setAttribute('aria-label', meta.title);

      var hd = document.createElement('div');
      hd.className = 'approval-section-hd';
      var leftHd = document.createElement('div');
      leftHd.className = 'approval-section-left';
      var h3 = document.createElement('h3');
      h3.className = 'approval-section-title';
      h3.textContent = meta.title;
      var cntBadge = document.createElement('span');
      cntBadge.className = 'approval-section-count';
      cntBadge.textContent = list.length + ' 筆';
      leftHd.appendChild(h3);
      leftHd.appendChild(cntBadge);
      hd.appendChild(leftHd);

      var subHd = document.createElement('span');
      subHd.className = 'approval-section-sub-inline';
      subHd.textContent = meta.subtitle;
      hd.appendChild(subHd);
      sec.appendChild(hd);

      if (!list.length) {
        var emptySec = document.createElement('div');
        emptySec.className = 'empty-state';
        emptySec.textContent = meta.emptyText;
        sec.appendChild(emptySec);
      } else {
        var listWrap = document.createElement('div');
        listWrap.className = 'post-list';
        list.forEach(function (p) {
          listWrap.appendChild(buildApprovalCard(p, Number(p.id) === Number(state.highlightedPostId)));
        });
        sec.appendChild(listWrap);
      }
      box.appendChild(sec);
    });
  }

  function focusApprovalPost(postId) {
    if (!postId) return;
    var groups = getApprovalGroups();
    var targetGroup = APPR ? APPR.findPostGroup(groups, postId) : null;
    if (!targetGroup) {
      state.highlightedPostId = null;
      var existing = null;
      for (var i = 0; i < state.posts.length; i++) {
        if (Number(state.posts[i].id) === Number(postId)) { existing = state.posts[i]; break; }
      }
      if (existing) {
        var stLabel = STATUS_LABELS[existing.status] || existing.status;
        showDeepLinkNotice('貼文 #' + postId + ' 目前狀態為「' + stLabel + '」，已不在待核可佇列中。', existing);
      } else {
        showDeepLinkNotice('找不到貼文 #' + postId + '，可能已移除或連結編號無效。', null);
      }
      return;
    }

    state.highlightedPostId = Number(postId);
    state.queueFilter = 'all';
    if (targetGroup === 'scheduled') state.scheduledOpen = true;
    renderApprovalQueue();

    var secTitle = (QUEUE_SECTION_META[targetGroup] && QUEUE_SECTION_META[targetGroup].title) || '佇列';
    showDeepLinkNotice('已為您定位至貼文 #' + postId + '（' + secTitle + '）。', null);

    var card = document.querySelector('#approval-queue [data-post-id="' + Number(postId) + '"]');
    if (card) {
      var reducedMotion = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      try {
        card.scrollIntoView({ behavior: reducedMotion ? 'auto' : 'smooth', block: 'center' });
      } catch (e) {
        card.scrollIntoView(true);
      }
      try {
        card.focus({ preventScroll: true });
      } catch (e) {}
    }
  }

  function renderAuditLogs() {
    var box = el('audit-list');
    box.textContent = '';
    var rows = state.auditLogs.filter(function (a) {
      if (state.auditType !== 'all' && a.approval_type !== state.auditType) return false;
      if (state.auditCat !== 'all' && a.routine_category !== state.auditCat) return false;
      return true;
    });
    if (!rows.length) {
      var empty = document.createElement('div');
      empty.className = 'empty-state';
      empty.textContent = '尚無符合條件的稽核紀錄。';
      box.appendChild(empty);
      return;
    }
    rows.forEach(function (a) {
      var card = document.createElement('article');
      card.className = 'post-card';
      var hd = document.createElement('div');
      hd.className = 'post-card-hd';
      var ttl = document.createElement('span');
      ttl.className = 'post-card-title';
      ttl.textContent = '#' + a.post_id + ' ' + (a.post_title || '（貼文）');
      hd.appendChild(ttl);
      var b = document.createElement('span');
      b.className = 'badge st-' + (a.to_status || 'draft');
      b.textContent = ACTION_LABELS[a.action] || a.action;
      hd.appendChild(b);
      card.appendChild(hd);

      var meta = document.createElement('div');
      meta.className = 'post-card-meta';
      var parts = ['時間：' + formatScheduledShort(a.created_at), '操作者：' + a.actor_email + '（' + a.actor_role + '）', '狀態：' + (a.from_status || '無') + ' → ' + (a.to_status || '無')];
      if (a.approval_type) parts.push('核可類型：' + a.approval_type);
      if (a.routine_category) parts.push('類別：' + (CATS_BY_KEY[a.routine_category] || a.routine_category));
      parts.forEach(function (txt) { var s = document.createElement('span'); s.textContent = txt; meta.appendChild(s); });
      card.appendChild(meta);

      if (a.note) {
        var note = document.createElement('p');
        note.className = 'post-card-body';
        note.textContent = a.note;
        card.appendChild(note);
      }
      box.appendChild(card);
    });
  }

  function refreshData() {
    return fetch('api.php?action=bootstrap', { method: 'GET', credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.ok) {
          state.posts = Array.isArray(data.posts) ? data.posts : [];
          state.auditLogs = Array.isArray(data.audit_logs) ? data.audit_logs : [];
          if (data.warroom) {
            state.warroom = data.warroom;
            renderWarroom();
          }
          updateBadges();
          if (state.tab === 'calendar') renderCalendar();
          if (state.tab === 'approval') { renderApprovalQueue(); renderAuditLogs(); }
        }
      });
  }

  function buildFormPayload() {
    var payload = {
      title: el('post-title').value.trim(),
      body: el('post-body').value,
      ig_body_override: el('ig-body').value,
      link_url: el('post-link').value.trim(),
      image_object_key: el('image-object-key').value.trim(),
      is_routine: isRoutineSelected() ? 1 : 0,
      routine_category: isRoutineSelected() ? el('routine-cat').value : '',
      scheduled_at: el('sched-date').value + ' ' + el('sched-time').value,
      targets: selectedTargets()
    };
    var idVal = el('post-id').value.trim();
    if (idVal) {
      payload.id = Number(idVal);
      payload.expected_updated_at = el('post-updated-at').value.trim();
    }
    return payload;
  }

  function saveThenTransition(mode) {
    clearFeedback();
    if (!BOOT.user.can_write) { showFeedback('danger', '目前身分僅可唯讀檢視。'); return; }
    var btnDraft = el('btn-save-draft');
    var btnMain = el('btn-submit-main');
    if (btnDraft) btnDraft.disabled = true;
    if (btnMain) btnMain.disabled = true;
    var unlock = function () {
      if (btnDraft) btnDraft.disabled = false;
      if (btnMain) btnMain.disabled = false;
    };
    apiPost('save_post', buildFormPayload()).then(function (res) {
      if (!res.ok || !res.body.ok) {
        unlock();
        showFeedback('danger', (res.body && res.body.errors && res.body.errors.length) ? res.body.errors.join('\n') : ((res.body && res.body.error) || '儲存失敗'));
        return;
      }
      var saved = res.body.post;
      if (mode === 'draft') {
        unlock();
        showFeedback('ok', res.body.notice || '草稿已儲存。');
        return refreshData().then(function () { if (saved && saved.id) loadPostIntoEditor(saved); });
      }
      var nextAct = (BOOT.user.role === 'approver' || (saved.is_routine && BOOT.user.can_self_approve_routine && !saved.was_rejected)) ? 'approve_post' : 'submit_post';
      var nextPayload = { id: saved.id };
      if (nextAct === 'approve_post') nextPayload.expected_updated_at = saved.updated_at;
      return apiPost(nextAct, nextPayload).then(function (r2) {
        unlock();
        if (!r2.ok || !r2.body.ok) {
          showFeedback('danger', (r2.body && r2.body.error) || '狀態轉換失敗');
          return refreshData().then(function () { if (saved && saved.id) loadPostIntoEditor(saved); });
        }
        showFeedback('ok', r2.body.notice || '已送出處理。');
        return refreshData().then(function () { resetFormToNew(); });
      });
    }).catch(function () { unlock(); showFeedback('danger', '網路連線異常。'); });
  }

  // Event bindings (with WAI-ARIA Tabs arrow-key navigation)
  TAB_NAMES.forEach(function (name, idx) {
    var tabBtn = el('tab-' + name);
    if (!tabBtn) return;
    tabBtn.addEventListener('click', function () { switchTab(name); });
    tabBtn.addEventListener('keydown', function (ev) {
      var nextIdx = null;
      if (ev.key === 'ArrowRight') nextIdx = (idx + 1) % TAB_NAMES.length;
      else if (ev.key === 'ArrowLeft') nextIdx = (idx - 1 + TAB_NAMES.length) % TAB_NAMES.length;
      else if (ev.key === 'Home') nextIdx = 0;
      else if (ev.key === 'End') nextIdx = TAB_NAMES.length - 1;
      if (nextIdx !== null) {
        ev.preventDefault();
        var nextName = TAB_NAMES[nextIdx];
        switchTab(nextName);
        el('tab-' + nextName).focus();
      }
    });
  });

  // Delegated click handler inside warroom view (survives client re-renders)
  var warroomView = el('view-warroom');
  if (warroomView) {
    warroomView.addEventListener('click', function (ev) {
      var target = ev.target;
      if (!target || !target.closest) return;
      var refBtn = target.closest('#btn-warroom-refresh');
      if (refBtn) {
        clearFeedback();
        refreshWarroom();
        return;
      }
      var filterBtn = target.closest('[data-warroom-filter]');
      if (filterBtn) {
        state.warroomFilter = filterBtn.getAttribute('data-warroom-filter') || 'all';
        applyWarroomFilter();
      }
    });
  }

  ['post-title', 'post-body', 'ig-body', 'post-link', 'sched-date', 'sched-time'].forEach(function (id) {
    el(id).addEventListener('input', updateComposeUI);
  });
  document.querySelectorAll('input[name="target"], input[name="is_routine"]').forEach(function (inp) {
    inp.addEventListener('change', updateComposeUI);
  });
  document.querySelectorAll('.chip-btn[data-time]').forEach(function (btn) {
    btn.addEventListener('click', function () {
      el('sched-time').value = btn.getAttribute('data-time') || '19:00';
      updateComposeUI();
    });
  });

  el('post-image').addEventListener('change', function (ev) {
    var f = ev.target.files && ev.target.files[0];
    if (!f) return;
    clearFeedback();
    el('upload-status').textContent = '圖片驗證並轉存 .jpg 中…';
    el('upload-status').classList.remove('hidden');
    var fd = new FormData();
    fd.append('image', f);
    fd.append('csrf_token', BOOT.csrfToken || '');
    fetch('api.php?action=upload_image', { method: 'POST', credentials: 'same-origin', headers: { 'X-CSRF-Token': BOOT.csrfToken || '' }, body: fd })
      .then(function (r) { return r.json().then(function (b) { return { ok: r.ok, body: b }; }); })
      .then(function (res) {
        el('upload-status').classList.add('hidden');
        if (!res.ok || !res.body.ok) { showFeedback('danger', (res.body && res.body.error) || '上傳失敗'); el('post-image').value = ''; return; }
        var m = res.body.media;
        el('image-object-key').value = m.object_key;
        el('image-public-url').value = m.public_url;
        el('upload-sub').textContent = '已轉存乾淨 .jpg（' + m.width + '×' + m.height + '）';
        updateComposeUI();
      });
  });

  el('btn-clear-img').addEventListener('click', function () {
    var key = el('image-object-key').value.trim();
    var postId = el('post-id').value.trim();
    el('image-object-key').value = '';
    el('image-public-url').value = '';
    el('post-image').value = '';
    updateComposeUI();
    if (key && !postId) apiPost('remove_image', { object_key: key }).catch(function () {});
  });

  el('post-form').addEventListener('submit', function (ev) { ev.preventDefault(); saveThenTransition('draft'); });
  el('btn-submit-main').addEventListener('click', function () { saveThenTransition('submit_or_approve'); });
  el('btn-reset-form').addEventListener('click', function () { clearFeedback(); resetFormToNew(); });
  el('btn-new-post').addEventListener('click', function () { clearFeedback(); resetFormToNew(); });

  el('pv-mode-fb').addEventListener('click', function () { state.previewMode = 'fb'; el('pv-mode-fb').setAttribute('aria-pressed', 'true'); el('pv-mode-ig').setAttribute('aria-pressed', 'false'); updateComposeUI(); });
  el('pv-mode-ig').addEventListener('click', function () { state.previewMode = 'ig'; el('pv-mode-fb').setAttribute('aria-pressed', 'false'); el('pv-mode-ig').setAttribute('aria-pressed', 'true'); updateComposeUI(); });
  if (CAL) {
    el('cal-mode-month').addEventListener('click', function () {
      state.monthStart = CAL.monthOnEnter(state.calMode, state.weekStart, state.monthStart);
      state.calMode = 'month';
      renderCalendar();
    });
  } else {
    el('cal-mode-month').classList.add('hidden');
  }
  el('cal-mode-week').addEventListener('click', function () { state.calMode = 'week'; renderCalendar(); });
  el('cal-mode-list').addEventListener('click', function () { state.calMode = 'list'; renderCalendar(); });
  el('btn-prev-week').addEventListener('click', function () {
    if (state.calMode === 'month') state.monthStart = CAL.addMonths(state.monthStart, -1);
    else state.weekStart = addDays(state.weekStart, -7);
    renderCalendar();
  });
  el('btn-this-week').addEventListener('click', function () {
    if (state.calMode === 'month') state.monthStart = CAL.monthStartOf(BOOT.today);
    else state.weekStart = mondayOf(BOOT.today);
    renderCalendar();
  });
  el('btn-next-week').addEventListener('click', function () {
    if (state.calMode === 'month') state.monthStart = CAL.addMonths(state.monthStart, 1);
    else state.weekStart = addDays(state.weekStart, 7);
    renderCalendar();
  });
  el('filter-status').addEventListener('change', function (ev) { state.filterStatus = ev.target.value; renderCalendar(); });
  el('filter-channel').addEventListener('change', function (ev) { state.filterChannel = ev.target.value; renderCalendar(); });
  el('audit-filter-type').addEventListener('change', function (ev) { state.auditType = ev.target.value; renderAuditLogs(); });
  el('audit-filter-cat').addEventListener('change', function (ev) { state.auditCat = ev.target.value; renderAuditLogs(); });

  // Deep-link support (e.g. from review notification URL: index.php?tab=approval&post_id=N)
  var deep = APPR
    ? APPR.parseApprovalDeepLink(window.location.search)
    : (function () {
        var p = new URLSearchParams(window.location.search);
        var pid = p.get('post_id');
        return {
          tab: p.get('tab'),
          postId: (pid && /^[1-9]\d*$/.test(pid)) ? Number(pid) : null
        };
      })();

  if (deep.tab === 'approval') {
    switchTab('approval');
    if (deep.postId) {
      window.requestAnimationFrame(function () { focusApprovalPost(deep.postId); });
    }
  } else if (deep.tab && TAB_NAMES.indexOf(deep.tab) !== -1) {
    switchTab(deep.tab);
  } else {
    applyWarroomFilter();
  }

  updateBadges();
  updateComposeUI();
})();
