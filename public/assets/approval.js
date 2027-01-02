/* Social Scheduler approval queue helpers — pure queue partitioning & deep-link logic shared by app.js and tests (no DOM). */
(function (root) {
  'use strict';

  var VALID_TABS = { warroom: true, compose: true, calendar: true, approval: true };
  var VALID_FILTERS = { all: true, pending: true, failed: true, scheduled: true };
  var TARGET_STATUS_LABELS = {
    pending: '待發布',
    dispatching: '發布中',
    published: '已發布',
    failed: '發布失敗',
    cancelled: '已取消'
  };

  function formatTargetStatus(status) {
    var key = String(status || '').trim();
    if (!key) return '未知狀態';
    return TARGET_STATUS_LABELS[key] || key;
  }

  /* Extract failed targets with safe normalized error metadata for queue failure boxes. */
  function extractFailedTargets(post) {
    var targets = (post && Array.isArray(post.targets)) ? post.targets : [];
    var out = [];
    targets.forEach(function (t) {
      if (!t || typeof t !== 'object') return;
      if (String(t.target_status || '') !== 'failed') return;
      var attempts = Number(t.attempt_count);
      out.push({
        channel_key: String(t.channel_key || ''),
        platform: String(t.platform || ''),
        target_status: 'failed',
        status_label: TARGET_STATUS_LABELS.failed,
        error_code: String(t.error_code || '').trim(),
        error_message: String(t.error_message || '').trim(),
        attempt_count: (Number.isFinite(attempts) && attempts > 0) ? Math.floor(attempts) : 0,
        last_attempt_at: String(t.last_attempt_at || '').trim()
      });
    });
    return out;
  }

  /* Extract YYYY-MM-DD and HH:MM from stored scheduled_at ISO/SQL string. */
  function splitScheduledDateTime(iso) {
    var raw = String(iso || '').trim();
    var m = /^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2})/.exec(raw);
    if (!m) return { date: '', time: '' };
    return { date: m[1], time: m[2] };
  }

  /* Validate and build 'YYYY-MM-DD HH:MM' payload accepted by social_parse_scheduled_at(). */
  function buildRescheduleValue(dateStr, timeStr) {
    var d = String(dateStr || '').trim();
    var t = String(timeStr || '').trim();
    var dm = /^(\d{4})-(\d{2})-(\d{2})$/.exec(d);
    var tm = /^(\d{2}):(\d{2})$/.exec(t);
    if (!dm || !tm) return null;
    var year = Number(dm[1]);
    var month = Number(dm[2]);
    var day = Number(dm[3]);
    var hour = Number(tm[1]);
    var minute = Number(tm[2]);
    if (month < 1 || month > 12 || day < 1 || day > 31) return null;
    if (hour < 0 || hour > 23 || minute < 0 || minute > 59) return null;
    var dt = new Date(Date.UTC(year, month - 1, day));
    if (
      dt.getUTCFullYear() !== year ||
      dt.getUTCMonth() + 1 !== month ||
      dt.getUTCDate() !== day
    ) {
      return null;
    }
    return d + ' ' + t;
  }

  /* Format a Date as 'YYYY-MM-DD HH:MM:SS' in the target IANA timezone (default Asia/Taipei). */
  function formatNowInTimeZone(nowDate, timeZone) {
    var d = (nowDate instanceof Date && !Number.isNaN(nowDate.getTime())) ? nowDate : new Date();
    var tz = String(timeZone || 'Asia/Taipei').trim() || 'Asia/Taipei';
    var fmt;
    try {
      fmt = new Intl.DateTimeFormat('en-CA', {
        timeZone: tz,
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hourCycle: 'h23'
      });
    } catch (e) {
      fmt = new Intl.DateTimeFormat('en-CA', {
        timeZone: 'Asia/Taipei',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        second: '2-digit',
        hourCycle: 'h23'
      });
    }
    var parts = {};
    fmt.formatToParts(d).forEach(function (part) {
      if (part.type !== 'literal') parts[part.type] = part.value;
    });
    var hour = parts.hour === '24' ? '00' : (parts.hour || '00');
    return parts.year + '-' + parts.month + '-' + parts.day + ' ' + hour + ':' + parts.minute + ':' + parts.second;
  }

  /* Return 'YYYY-MM-DD' for today in the target IANA timezone (for input[type=date].min). */
  function todayInTimeZone(nowDate, timeZone) {
    return formatNowInTimeZone(nowDate, timeZone).slice(0, 10);
  }

  /* Check that a 'YYYY-MM-DD HH:MM' reschedule value is strictly in the future in timeZone. */
  function isRescheduleTimeFuture(schedVal, nowDate, timeZone) {
    var m = /^(\d{4}-\d{2}-\d{2}) (\d{2}:\d{2})$/.exec(String(schedVal || '').trim());
    if (!m) return false;
    var canonical = buildRescheduleValue(m[1], m[2]);
    if (!canonical) return false;
    var nowStr = formatNowInTimeZone(nowDate, timeZone);
    return (canonical + ':00') > nowStr;
  }

  /* Determine whether the current user can reschedule a scheduled post:
     - 'direct': updates scheduled_at directly without reverting to draft (approver, or editor on self_routine)
     - 'downgrade': editor within own/routine scope on an approver-approved post (backend reverts to draft)
     - 'forbidden': read-only viewer, non-scheduled post, or editor outside own/routine scope */
  function rescheduleModeForUser(user, post) {
    if (!user || !user.can_write || !post || String(post.status || '') !== 'scheduled') {
      return 'forbidden';
    }
    if (user.role === 'approver') return 'direct';
    if (user.role === 'editor') {
      var actor = String(user.email || '').trim().toLowerCase();
      var owner = String(post.created_by || '').trim().toLowerCase();
      var isOwn = actor !== '' && owner !== '' && actor === owner;
      var isRoutine = Number(post.is_routine) === 1;
      if (!isOwn && !isRoutine) return 'forbidden';
      return String(post.approval_type || '') === 'self_routine' ? 'direct' : 'downgrade';
    }
    return 'forbidden';
  }

  function compareByScheduleAsc(a, b) {
    var sa = String((a && a.scheduled_at) || '');
    var sb = String((b && b.scheduled_at) || '');
    if (sa !== sb) return sa.localeCompare(sb);
    return Number((a && a.id) || 0) - Number((b && b.id) || 0);
  }

  /* Partition actionable posts into 3 urgency-ordered buckets:
     1. pending   (pending_approval)   — pinned at top
     2. failed    (failed / partial_failed)
     3. scheduled (scheduled)          — collapsible section
     Each bucket is sorted by scheduled_at ascending (tie-break by id ascending). */
  function partitionApprovalQueue(posts) {
    var pending = [];
    var failed = [];
    var scheduled = [];

    (posts || []).forEach(function (p) {
      if (!p || typeof p !== 'object') return;
      var st = String(p.status || '');
      if (st === 'pending_approval') pending.push(p);
      else if (st === 'failed' || st === 'partial_failed') failed.push(p);
      else if (st === 'scheduled') scheduled.push(p);
    });

    pending.sort(compareByScheduleAsc);
    failed.sort(compareByScheduleAsc);
    scheduled.sort(compareByScheduleAsc);

    return {
      pending: pending,
      failed: failed,
      scheduled: scheduled,
      total: pending.length + failed.length + scheduled.length
    };
  }

  /* Parse ?tab=...&post_id=N safely. Only strictly positive integer post_id is accepted. */
  function parseApprovalDeepLink(search) {
    var raw = String(search || '');
    if (raw.charAt(0) === '?') raw = raw.slice(1);
    var tab = null;
    var postId = null;

    if (raw !== '') {
      raw.split('&').forEach(function (pair) {
        if (!pair) return;
        var eq = pair.indexOf('=');
        var k = eq === -1 ? pair : pair.slice(0, eq);
        var v = eq === -1 ? '' : pair.slice(eq + 1);
        try {
          k = decodeURIComponent(k.replace(/\+/g, ' '));
          v = decodeURIComponent(v.replace(/\+/g, ' '));
        } catch (e) {
          return;
        }
        if (k === 'tab' && VALID_TABS[v]) {
          tab = v;
        } else if (k === 'post_id' && /^[1-9]\d*$/.test(v.trim())) {
          var parsed = Number(v.trim());
          if (Number.isSafeInteger(parsed) && parsed > 0) postId = parsed;
        }
      });
    }

    return { tab: tab, postId: postId };
  }

  /* Locate which approval bucket holds postId ('pending' | 'failed' | 'scheduled' | null). */
  function findPostGroup(groups, postId) {
    if (!groups || !postId) return null;
    var target = Number(postId);
    if (!Number.isSafeInteger(target) || target <= 0) return null;
    var keys = ['pending', 'failed', 'scheduled'];
    for (var i = 0; i < keys.length; i++) {
      var list = groups[keys[i]] || [];
      for (var j = 0; j < list.length; j++) {
        if (Number(list[j].id) === target) return keys[i];
      }
    }
    return null;
  }

  /* Should the collapsible '已核可排程' section start open?
     Open if deep-linked directly to a scheduled post, or if there are zero pending & failed posts. */
  function defaultScheduledOpen(groups, targetGroup) {
    if (targetGroup === 'scheduled') return true;
    if (!groups) return false;
    return (groups.pending || []).length === 0 && (groups.failed || []).length === 0;
  }

  /* Normalize active filter key and return which sections should be rendered. */
  function visibleSectionsForFilter(activeFilter) {
    var f = VALID_FILTERS[activeFilter] ? activeFilter : 'all';
    if (f === 'all') return ['pending', 'failed', 'scheduled'];
    return [f];
  }

  var api = {
    TARGET_STATUS_LABELS: TARGET_STATUS_LABELS,
    formatTargetStatus: formatTargetStatus,
    extractFailedTargets: extractFailedTargets,
    splitScheduledDateTime: splitScheduledDateTime,
    buildRescheduleValue: buildRescheduleValue,
    formatNowInTimeZone: formatNowInTimeZone,
    todayInTimeZone: todayInTimeZone,
    isRescheduleTimeFuture: isRescheduleTimeFuture,
    rescheduleModeForUser: rescheduleModeForUser,
    partitionApprovalQueue: partitionApprovalQueue,
    parseApprovalDeepLink: parseApprovalDeepLink,
    findPostGroup: findPostGroup,
    defaultScheduledOpen: defaultScheduledOpen,
    visibleSectionsForFilter: visibleSectionsForFilter
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = api;
  } else {
    root.SocialApproval = api;
  }
})(typeof self !== 'undefined' ? self : this);
