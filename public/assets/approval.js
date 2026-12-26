/* Social Scheduler approval queue helpers — pure queue partitioning & deep-link logic shared by app.js and tests (no DOM). */
(function (root) {
  'use strict';

  var VALID_TABS = { compose: true, calendar: true, approval: true };
  var VALID_FILTERS = { all: true, pending: true, failed: true, scheduled: true };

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
