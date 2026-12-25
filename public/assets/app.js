/* Social Scheduler W2 frontend logic — Vanilla JS, zero dependencies, DOM-safe rendering */
(function () {
  'use strict';

  var bootEl = document.getElementById('social-bootstrap');
  if (!bootEl) {
    return;
  }
  var BOOT = JSON.parse(bootEl.textContent || '{}');
  var CAL = window.SocialCalendar || null;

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

  var LOCKED_STATUSES = ['publishing', 'published', 'partial_failed', 'failed', 'cancelled'];

  var CHANNELS_BY_KEY = {};
  (BOOT.channels || []).forEach(function (ch) {
    CHANNELS_BY_KEY[ch.key] = ch;
  });

  var CATS_BY_KEY = {};
  (BOOT.routineCategories || []).forEach(function (c) {
    CATS_BY_KEY[c.key] = c.label;
  });

  var state = {
    tab: 'compose',
    previewMode: 'fb',
    calMode: 'week',
    weekStart: mondayOf(BOOT.today || new Date().toISOString().slice(0, 10)),
    monthStart: CAL ? CAL.monthStartOf(BOOT.today || new Date().toISOString().slice(0, 10)) : '',
    filterStatus: 'all',
    filterChannel: 'all',
    auditType: 'all',
    auditCat: 'all',
    editingPost: null,
    posts: Array.isArray(BOOT.posts) ? BOOT.posts : [],
    auditLogs: Array.isArray(BOOT.auditLogs) ? BOOT.auditLogs : []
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

  function formatYmd(d) {
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate());
  }

  function addDays(ymd, delta) {
    var d = parseYmd(ymd);
    d.setDate(d.getDate() + delta);
    return formatYmd(d);
  }

  function mondayOf(ymd) {
    var d = parseYmd(ymd);
    var day = d.getDay(); // 0 Sun .. 6 Sat
    var diff = day === 0 ? -6 : (1 - day);
    d.setDate(d.getDate() + diff);
    return formatYmd(d);
  }

  function weekdayLabel(ymd) {
    var names = ['日', '一', '二', '三', '四', '五', '六'];
    var d = parseYmd(ymd);
    return pad2(d.getMonth() + 1) + '/' + pad2(d.getDate()) + '（' + names[d.getDay()] + '）';
  }

  function normalizeBody(raw) {
    return String(raw || '')
      .replace(/\r\n|\r/g, '\n')
      .split('\n')
      .map(function (line) { return line.replace(/[ \t]+$/, ''); })
      .join('\n')
      .replace(/\n{3,}/g, '\n\n')
      .trim();
  }

  function showFeedback(kind, text) {
    var box = el('feedback-box');
    box.className = 'alert alert-' + kind;
    box.textContent = text;
    box.classList.remove('hidden');
    box.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  }

  function clearFeedback() {
    el('feedback-box').classList.add('hidden');
  }

  function selectedTargets() {
    return Array.prototype.slice
      .call(document.querySelectorAll('input[name="target"]:checked'))
      .map(function (inp) { return inp.value; });
  }

  function hasIgSelected() {
    return selectedTargets().some(function (v) { return v.endsWith(':ig'); });
  }

  function isRoutineSelected() {
    var r = document.querySelector('input[name="is_routine"]:checked');
    return r ? r.value === '1' : true;
  }

  function formatTargetLabel(chKey, platform) {
    var ch = CHANNELS_BY_KEY[chKey];
    var name = ch ? ch.name : chKey;
    return name + ' ' + String(platform || '').toUpperCase();
  }

  function formatScheduledShort(iso) {
    if (!iso || iso.length < 16) return iso || '';
    return iso.slice(0, 10) + ' ' + iso.slice(11, 16);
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
    var imgMark = el('img-req-mark');
    imgMark.textContent = igReq ? '*（已勾選 IG 必填）' : '（選填，僅發 FB 可不附圖）';
    imgMark.className = igReq ? 'req' : '';

    var title = el('post-title').value;
    var titleLen = Array.from(title.trim()).length;
    el('title-count').textContent = titleLen + '／60 字';
    el('title-count').className = titleLen > 60 ? 'text-danger' : '';

    var body = el('post-body').value;
    var igOverride = el('ig-body').value;
    var normBody = normalizeBody(body);
    var normIg = normalizeBody(igOverride);
    var effectiveIg = normIg || normBody;
    var bodyLen = Array.from(normBody).length;
    var igLen = Array.from(effectiveIg).length;

    var charEl = el('char-count');
    charEl.textContent = '主文案 ' + bodyLen + ' 字｜IG 有效文案 ' + igLen + '／2,200 字';
    charEl.className = ((igReq && igLen > 2200) || Array.from(normIg).length > 2200) ? 'text-danger' : '';

    var imgUrl = el('image-public-url').value.trim();
    var imgKey = el('image-object-key').value.trim();
    var hasImg = imgUrl !== '' && imgKey !== '';
    var linkUrl = el('post-link').value.trim();

    var linkHint = el('link-photo-hint');
    if (linkUrl && hasImg) {
      linkHint.textContent = '已附圖片時，FB 將發相片貼文並把連結附於文末，不產生連結預覽卡（IG 忽略連結欄位）。';
    } else if (linkUrl) {
      linkHint.textContent = '未附圖片時，FB 將發布連結預覽卡貼文；IG 不使用此欄位。';
    } else {
      linkHint.textContent = '選填：若附圖則自動附於 FB 文末；未附圖則發 FB 連結預覽卡。';
    }

    // Upload preview card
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

    // Phone preview
    var tgs = selectedTargets().map(function (v) {
      var parts = v.split(':');
      return formatTargetLabel(parts[0], parts[1]);
    });
    el('pv-pages').textContent = tgs.length ? tgs.join('・') : '尚未選擇粉專';
    el('pv-time').textContent = '預計 ' + (el('sched-date').value || '未定日期') + ' ' + (el('sched-time').value || '--:--') + ' 發布';

    var previewText = '';
    if (state.previewMode === 'ig') {
      previewText = effectiveIg || '（尚未輸入 IG 文案）';
    } else {
      previewText = normBody || '（尚未輸入貼文文案）';
      if (linkUrl && hasImg && previewText.indexOf(linkUrl) === -1) {
        previewText += '\n\n' + linkUrl;
      }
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
    el('cnt-cal').textContent = String(state.posts.length);
    var pending = state.posts.filter(function (p) { return p.status === 'pending_approval'; }).length;
    el('cnt-pending').textContent = String(pending);
  }

  function switchTab(tab) {
    state.tab = tab;
    ['compose', 'calendar', 'approval'].forEach(function (name) {
      var active = name === tab;
      var btn = el('tab-' + name);
      btn.setAttribute('aria-selected', active ? 'true' : 'false');
      btn.setAttribute('tabindex', active ? '0' : '-1');
      el('view-' + name).classList.toggle('hidden', !active);
    });
    if (tab === 'calendar') {
      renderCalendar();
    } else if (tab === 'approval') {
      renderAuditLogs();
    }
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
    var catSel = el('routine-cat');
    if (catSel && catSel.options.length > 0) catSel.selectedIndex = 0;

    document.querySelectorAll('input[name="target"]').forEach(function (inp, idx) {
      inp.checked = (idx === 0 && inp.value.endsWith(':fb'));
    });

    el('btn-save-draft').textContent = '儲存草稿';
    el('btn-save-draft').disabled = !BOOT.user.can_write;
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
    if (locked) {
      banner.textContent = '此貼文目前狀態為「' + (STATUS_LABELS[post.status] || post.status) + '」，已鎖定禁止修改內容或排程時間。';
      banner.classList.remove('hidden');
    } else if (post.status === 'scheduled') {
      banner.textContent = '提醒：此貼文已核可排程。若修改任一實質內容（標題、文案、圖片、連結或粉專），儲存後將強制退回「草稿」並寫入 edit_after_approve 稽核紀錄。';
      banner.classList.remove('hidden');
    } else {
      banner.textContent = '目前編輯狀態：' + (STATUS_LABELS[post.status] || post.status) + '（建立者：' + post.created_by + '）。';
      banner.classList.remove('hidden');
    }

    el('post-title').value = post.title || '';
    el('post-body').value = post.body || '';
    el('ig-body').value = post.ig_body_override || '';
    el('ig-override-box').open = Boolean(post.ig_body_override);
    el('post-link').value = post.link_url || '';
    el('image-object-key').value = post.image_object_key || '';
    el('image-public-url').value = post.image_public_url || '';
    el('post-image').value = '';

    var rVal = post.is_routine ? '1' : '0';
    var rInput = document.querySelector('input[name="is_routine"][value="' + rVal + '"]');
    if (rInput) rInput.checked = true;
    if (post.routine_category) {
      el('routine-cat').value = post.routine_category;
    }

    var iso = String(post.scheduled_at || '');
    if (iso.length >= 16) {
      el('sched-date').value = iso.slice(0, 10);
      el('sched-time').value = iso.slice(11, 16);
    }

    var targetSet = {};
    (post.targets || []).forEach(function (t) {
      targetSet[t.channel_key + ':' + t.platform] = true;
    });
    document.querySelectorAll('input[name="target"]').forEach(function (inp) {
      inp.checked = Boolean(targetSet[inp.value]);
    });

    el('btn-save-draft').textContent = '儲存更新';
    el('btn-save-draft').disabled = !BOOT.user.can_write || locked;
    updateComposeUI();
    clearFeedback();
    switchTab('compose');
  }

  function filteredPosts() {
    return state.posts.filter(function (p) {
      if (state.filterStatus !== 'all' && p.status !== state.filterStatus) {
        return false;
      }
      if (state.filterChannel !== 'all') {
        var match = (p.targets || []).some(function (t) { return t.channel_key === state.filterChannel; });
        if (!match) return false;
      }
      return true;
    });
  }

  function createStatusBadge(status) {
    var span = document.createElement('span');
    span.className = 'badge st-' + status;
    span.textContent = STATUS_LABELS[status] || status;
    return span;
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
        empty.textContent = '目前沒有符合條件的貼文，請切換篩選或到「貼文編輯」建立草稿。';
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
        var title = document.createElement('span');
        title.className = 'post-card-title';
        title.textContent = '#' + p.id + ' ' + p.title;
        hd.appendChild(title);
        hd.appendChild(createStatusBadge(p.status));
        card.appendChild(hd);

        var meta = document.createElement('div');
        meta.className = 'post-card-meta';
        var targetsText = (p.targets || []).map(function (t) {
          return formatTargetLabel(t.channel_key, t.platform);
        }).join('、');
        var typeText = p.is_routine
          ? ('例行：' + (CATS_BY_KEY[p.routine_category] || p.routine_category || '未分類'))
          : '非例行';
        [
          '排程：' + formatScheduledShort(p.scheduled_at),
          '粉專：' + (targetsText || '無'),
          '類型：' + typeText,
          '建立：' + p.created_by
        ].forEach(function (txt) {
          var s = document.createElement('span');
          s.textContent = txt;
          meta.appendChild(s);
        });
        card.appendChild(meta);

        var bodyP = document.createElement('p');
        bodyP.className = 'post-card-body';
        var snippet = String(p.body || '');
        bodyP.textContent = snippet.length > 140 ? snippet.slice(0, 140) + '…' : snippet;
        card.appendChild(bodyP);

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

      var dayPosts = list.filter(function (p) {
        return String(p.scheduled_at || '').slice(0, 10) === dayKey;
      });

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
          meta.textContent = (p.targets || []).map(function (t) {
            return formatTargetLabel(t.channel_key, t.platform);
          }).join('・');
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
      var title = document.createElement('span');
      title.className = 'post-card-title';
      title.textContent = '#' + a.post_id + ' ' + (a.post_title || '（貼文）');
      hd.appendChild(title);

      var actBadge = document.createElement('span');
      actBadge.className = 'badge st-' + (a.to_status || 'draft');
      actBadge.textContent = ACTION_LABELS[a.action] || a.action;
      hd.appendChild(actBadge);
      card.appendChild(hd);

      var meta = document.createElement('div');
      meta.className = 'post-card-meta';
      var parts = [
        '時間：' + formatScheduledShort(a.created_at),
        '操作者：' + a.actor_email + '（' + a.actor_role + '）',
        '狀態：' + (a.from_status || '無') + ' → ' + (a.to_status || '無')
      ];
      if (a.approval_type) parts.push('核可類型：' + a.approval_type);
      if (a.routine_category) parts.push('類別：' + (CATS_BY_KEY[a.routine_category] || a.routine_category));
      parts.forEach(function (txt) {
        var s = document.createElement('span');
        s.textContent = txt;
        meta.appendChild(s);
      });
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
    return fetch('api.php?action=bootstrap', {
      method: 'GET',
      credentials: 'same-origin'
    })
      .then(function (r) { return r.json(); })
      .then(function (data) {
        if (data && data.ok) {
          state.posts = Array.isArray(data.posts) ? data.posts : [];
          state.auditLogs = Array.isArray(data.audit_logs) ? data.audit_logs : [];
          updateBadges();
          if (state.tab === 'calendar') renderCalendar();
          if (state.tab === 'approval') renderAuditLogs();
        }
      });
  }

  function handleImageUpload(file) {
    if (!file) return;
    clearFeedback();
    var statusEl = el('upload-status');
    statusEl.textContent = '圖片驗證並轉存 .jpg 中…';
    statusEl.classList.remove('hidden');

    var fd = new FormData();
    fd.append('image', file);
    fd.append('csrf_token', BOOT.csrfToken || '');
    var existingKey = el('image-object-key').value.trim();
    if (existingKey && !el('post-id').value) {
      fd.append('replace_object_key', existingKey);
    }

    fetch('api.php?action=upload_image', {
      method: 'POST',
      credentials: 'same-origin',
      headers: { 'X-CSRF-Token': BOOT.csrfToken || '' },
      body: fd
    })
      .then(function (r) {
        return r.json().then(function (body) { return { ok: r.ok, body: body }; });
      })
      .then(function (res) {
        statusEl.classList.add('hidden');
        if (!res.ok || !res.body.ok) {
          showFeedback('danger', (res.body && res.body.error) || '圖片上傳失敗。');
          el('post-image').value = '';
          return;
        }
        var m = res.body.media;
        el('image-object-key').value = m.object_key;
        el('image-public-url').value = m.public_url;
        var kb = Math.max(1, Math.round((m.size_bytes || 0) / 1024));
        el('upload-sub').textContent = '已轉存乾淨 .jpg（' + m.width + '×' + m.height + '，約 ' + kb + ' KB）';
        updateComposeUI();
        showFeedback('ok', '圖片已驗證並轉存為乾淨 .jpg。');
      })
      .catch(function () {
        statusEl.classList.add('hidden');
        showFeedback('danger', '網路連線異常，圖片上傳失敗。');
      });
  }

  function handleClearImage() {
    var key = el('image-object-key').value.trim();
    var postId = el('post-id').value.trim();
    el('image-object-key').value = '';
    el('image-public-url').value = '';
    el('post-image').value = '';
    updateComposeUI();

    if (key && !postId) {
      fetch('api.php?action=remove_image', {
        method: 'POST',
        credentials: 'same-origin',
        headers: {
          'Content-Type': 'application/json',
          'X-CSRF-Token': BOOT.csrfToken || ''
        },
        body: JSON.stringify({ object_key: key })
      }).catch(function () {});
    }
  }

  function validateClientForm() {
    var errs = [];
    var targets = selectedTargets();
    if (!targets.length) errs.push('請至少勾選一個粉專與發布平台。');

    var title = el('post-title').value.trim();
    var titleLen = Array.from(title).length;
    if (!titleLen) errs.push('請填寫日曆顯示標題。');
    else if (titleLen > 60) errs.push('日曆顯示標題不可超過 60 字。');

    var body = normalizeBody(el('post-body').value);
    if (!body) errs.push('請填寫貼文主文案。');

    var igOverride = normalizeBody(el('ig-body').value);
    var igReq = hasIgSelected();
    var effectiveIgLen = Array.from(igOverride || body).length;
    if (Array.from(igOverride).length > 2200) {
      errs.push('IG 專用文案超過 2,200 字上限。');
    } else if (igReq && effectiveIgLen > 2200) {
      errs.push('已勾選 IG，有效文案超過 2,200 字上限（目前 ' + effectiveIgLen + ' 字）。');
    }

    var hasImg = el('image-object-key').value.trim() !== '' && el('image-public-url').value.trim() !== '';
    if (igReq && !hasImg) {
      errs.push('已勾選 Instagram 平台，請先上傳一張圖片。');
    }

    var linkUrl = el('post-link').value.trim();
    if (linkUrl && !/^https:\/\/\S+$/i.test(linkUrl)) {
      errs.push('附加連結必須以 https:// 開頭。');
    }

    if (!el('sched-date').value || !el('sched-time').value) {
      errs.push('請選擇預定發布日期與時間。');
    }

    return errs;
  }

  function handleSubmit(ev) {
    ev.preventDefault();
    clearFeedback();
    if (!BOOT.user.can_write) {
      showFeedback('danger', '目前身分僅可唯讀檢視，無法儲存貼文。');
      return;
    }

    var errs = validateClientForm();
    if (errs.length) {
      showFeedback('danger', errs.join('\n'));
      return;
    }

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

    var btn = el('btn-save-draft');
    btn.disabled = true;

    fetch('api.php?action=save_post', {
      method: 'POST',
      credentials: 'same-origin',
      headers: {
        'Content-Type': 'application/json',
        'X-CSRF-Token': BOOT.csrfToken || ''
      },
      body: JSON.stringify(payload)
    })
      .then(function (r) {
        return r.json().then(function (body) { return { ok: r.ok, body: body }; });
      })
      .then(function (res) {
        btn.disabled = false;
        if (!res.ok || !res.body.ok) {
          var msg = (res.body && res.body.errors && res.body.errors.length)
            ? res.body.errors.join('\n')
            : ((res.body && res.body.error) || '儲存失敗。');
          showFeedback('danger', msg);
          return;
        }
        var saved = res.body.post;
        showFeedback('ok', res.body.notice || '貼文已儲存。');
        return refreshData().then(function () {
          if (saved && saved.id) {
            loadPostIntoEditor(saved);
            showFeedback('ok', res.body.notice || '貼文已儲存。');
          }
        });
      })
      .catch(function () {
        btn.disabled = false;
        showFeedback('danger', '網路連線異常，儲存貼文失敗。');
      });
  }

  // Event bindings (with WAI-ARIA Tabs arrow-key navigation)
  var TAB_NAMES = ['compose', 'calendar', 'approval'];
  TAB_NAMES.forEach(function (name, idx) {
    var tabBtn = el('tab-' + name);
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
    if (f) handleImageUpload(f);
  });
  el('btn-clear-img').addEventListener('click', handleClearImage);
  el('post-form').addEventListener('submit', handleSubmit);
  el('btn-reset-form').addEventListener('click', function () {
    clearFeedback();
    resetFormToNew();
  });
  el('btn-new-post').addEventListener('click', function () {
    clearFeedback();
    resetFormToNew();
  });

  el('pv-mode-fb').addEventListener('click', function () {
    state.previewMode = 'fb';
    el('pv-mode-fb').setAttribute('aria-pressed', 'true');
    el('pv-mode-ig').setAttribute('aria-pressed', 'false');
    updateComposeUI();
  });
  el('pv-mode-ig').addEventListener('click', function () {
    state.previewMode = 'ig';
    el('pv-mode-fb').setAttribute('aria-pressed', 'false');
    el('pv-mode-ig').setAttribute('aria-pressed', 'true');
    updateComposeUI();
  });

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

  updateBadges();
  updateComposeUI();
})();
