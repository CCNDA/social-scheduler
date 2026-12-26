/* UX #1 approval queue partitioning & deep-link helper tests (run: node tests/test_approval_queue.js) */
'use strict';
var assert = require('assert');
var path = require('path');
var appr = require(path.join(__dirname, '..', 'public', 'assets', 'approval.js'));

// 1. partitionApprovalQueue: splits into pending -> failed -> scheduled, excludes non-actionable, sorts ascending
var mixed = [
  { id: 6, status: 'partial_failed', scheduled_at: '2026-12-24T21:00:00+08:00' },
  { id: 3, status: 'scheduled', scheduled_at: '2026-12-25T20:00:00+08:00' },
  { id: 7, status: 'published', scheduled_at: '2026-12-23T09:00:00+08:00' },
  { id: 2, status: 'pending_approval', scheduled_at: '2026-12-28T12:00:00+08:00' },
  { id: 8, status: 'draft', scheduled_at: '2026-12-30T09:00:00+08:00' },
  { id: 1, status: 'pending_approval', scheduled_at: '2026-12-26T19:00:00+08:00' },
  { id: 9, status: 'scheduled', scheduled_at: '2026-12-27T19:00:00+08:00' },
  { id: 11, status: 'failed', scheduled_at: '2026-12-24T18:00:00+08:00' },
  { id: 12, status: 'cancelled', scheduled_at: '2026-12-25T10:00:00+08:00' },
  { id: 13, status: 'publishing', scheduled_at: '2026-12-25T11:00:00+08:00' },
  { id: 4, status: 'scheduled', scheduled_at: '2026-12-25T20:00:00+08:00' }
];
var g = appr.partitionApprovalQueue(mixed);
assert.deepStrictEqual(g.pending.map(function (p) { return p.id; }), [1, 2], 'pending_approval pinned & sorted by scheduled_at asc');
assert.deepStrictEqual(g.failed.map(function (p) { return p.id; }), [11, 6], 'failed + partial_failed grouped & sorted');
assert.deepStrictEqual(g.scheduled.map(function (p) { return p.id; }), [3, 4, 9], 'scheduled sorted by scheduled_at then id asc');
assert.strictEqual(g.total, 7, 'non-actionable statuses (draft/published/cancelled/publishing) excluded');

// Empty / null input safety
var empty = appr.partitionApprovalQueue(null);
assert.strictEqual(empty.total, 0);
assert.deepStrictEqual(empty.pending, []);
assert.deepStrictEqual(empty.failed, []);
assert.deepStrictEqual(empty.scheduled, []);

// 2. parseApprovalDeepLink: valid & negative controls
assert.deepStrictEqual(appr.parseApprovalDeepLink('?tab=approval&post_id=2'), { tab: 'approval', postId: 2 });
assert.deepStrictEqual(appr.parseApprovalDeepLink('post_id=42&tab=approval'), { tab: 'approval', postId: 42 });
assert.deepStrictEqual(appr.parseApprovalDeepLink('?tab=calendar'), { tab: 'calendar', postId: null });
assert.deepStrictEqual(appr.parseApprovalDeepLink('?tab=evil&post_id=0'), { tab: null, postId: null }, 'invalid tab & zero post_id rejected');
assert.deepStrictEqual(appr.parseApprovalDeepLink('?tab=approval&post_id=-5'), { tab: 'approval', postId: null }, 'negative post_id rejected');
assert.deepStrictEqual(appr.parseApprovalDeepLink('?tab=approval&post_id=2<script>'), { tab: 'approval', postId: null }, 'XSS-like post_id rejected');
assert.deepStrictEqual(appr.parseApprovalDeepLink('?tab=approval&post_id=012'), { tab: 'approval', postId: null }, 'leading-zero post_id rejected');
assert.deepStrictEqual(appr.parseApprovalDeepLink('?tab=approval&post_id=%E0%A4%A'), { tab: 'approval', postId: null }, 'malformed percent-encoding ignored safely');

// 3. findPostGroup
assert.strictEqual(appr.findPostGroup(g, 2), 'pending');
assert.strictEqual(appr.findPostGroup(g, '6'), 'failed');
assert.strictEqual(appr.findPostGroup(g, 9), 'scheduled');
assert.strictEqual(appr.findPostGroup(g, 7), null, 'published post is not in approval queue');
assert.strictEqual(appr.findPostGroup(g, 0), null);
assert.strictEqual(appr.findPostGroup(g, null), null);

// 4. defaultScheduledOpen
assert.strictEqual(appr.defaultScheduledOpen(g, null), false, 'collapsed by default when pending or failed exist');
assert.strictEqual(appr.defaultScheduledOpen(g, 'pending'), false, 'stays collapsed when deep-link targets pending');
assert.strictEqual(appr.defaultScheduledOpen(g, 'scheduled'), true, 'auto-opens when deep-link targets a scheduled post');
var onlyScheduled = appr.partitionApprovalQueue([{ id: 3, status: 'scheduled', scheduled_at: '2026-12-26T10:00:00+08:00' }]);
assert.strictEqual(appr.defaultScheduledOpen(onlyScheduled, null), true, 'auto-opens when no pending or failed items exist');
var onlyFailed = appr.partitionApprovalQueue([
  { id: 6, status: 'partial_failed', scheduled_at: '2026-12-24T21:00:00+08:00' },
  { id: 3, status: 'scheduled', scheduled_at: '2026-12-26T10:00:00+08:00' }
]);
assert.strictEqual(appr.defaultScheduledOpen(onlyFailed, null), false, 'stays collapsed when failed items need attention');

// 5. visibleSectionsForFilter
assert.deepStrictEqual(appr.visibleSectionsForFilter('all'), ['pending', 'failed', 'scheduled']);
assert.deepStrictEqual(appr.visibleSectionsForFilter('pending'), ['pending']);
assert.deepStrictEqual(appr.visibleSectionsForFilter('failed'), ['failed']);
assert.deepStrictEqual(appr.visibleSectionsForFilter('scheduled'), ['scheduled']);
assert.deepStrictEqual(appr.visibleSectionsForFilter('unknown'), ['pending', 'failed', 'scheduled'], 'invalid filter falls back to all');

console.log('test_approval_queue.js: all assertions passed');
