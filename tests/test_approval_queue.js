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
assert.deepStrictEqual(appr.parseApprovalDeepLink('?tab=warroom'), { tab: 'warroom', postId: null });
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

// 6. UX #2: formatTargetStatus (Chinese mapping + negative controls)
assert.strictEqual(appr.formatTargetStatus('pending'), '待發布');
assert.strictEqual(appr.formatTargetStatus('dispatching'), '發布中');
assert.strictEqual(appr.formatTargetStatus('published'), '已發布');
assert.strictEqual(appr.formatTargetStatus('failed'), '發布失敗');
assert.strictEqual(appr.formatTargetStatus('cancelled'), '已取消');
assert.strictEqual(appr.formatTargetStatus('custom_status'), 'custom_status', 'unknown status preserved as-is');
assert.strictEqual(appr.formatTargetStatus(''), '未知狀態', 'empty status falls back cleanly');
assert.strictEqual(appr.formatTargetStatus(null), '未知狀態', 'null status falls back cleanly');

// 7. UX #2: extractFailedTargets (extracts only failed targets with normalized error metadata)
var partialPost = {
  id: 6,
  status: 'partial_failed',
  targets: [
    { channel_key: 'main', platform: 'fb', target_status: 'published', error_code: '', error_message: '', attempt_count: 1 },
    { channel_key: 'main', platform: 'ig', target_status: 'failed', error_code: ' 190 ', error_message: '  Access token expired <script>  ', attempt_count: '2', last_attempt_at: '2026-12-26T21:00:00+08:00' },
    { channel_key: 'youth', platform: 'fb', target_status: 'pending', error_code: '', error_message: '', attempt_count: 0 }
  ]
};
var failedList = appr.extractFailedTargets(partialPost);
assert.strictEqual(failedList.length, 1, 'only failed targets extracted');
assert.deepStrictEqual(failedList[0], {
  channel_key: 'main',
  platform: 'ig',
  target_status: 'failed',
  status_label: '發布失敗',
  error_code: '190',
  error_message: 'Access token expired <script>',
  attempt_count: 2,
  last_attempt_at: '2026-12-26T21:00:00+08:00'
});
assert.deepStrictEqual(appr.extractFailedTargets({ id: 7, targets: [{ target_status: 'published' }] }), []);
assert.deepStrictEqual(appr.extractFailedTargets(null), []);

// 8. UX #2: splitScheduledDateTime & buildRescheduleValue (valid + calendar/negative controls)
assert.deepStrictEqual(appr.splitScheduledDateTime('2026-12-28T19:30:00+08:00'), { date: '2026-12-28', time: '19:30' });
assert.deepStrictEqual(appr.splitScheduledDateTime('2026-12-28 08:05'), { date: '2026-12-28', time: '08:05' });
assert.deepStrictEqual(appr.splitScheduledDateTime(''), { date: '', time: '' });
assert.deepStrictEqual(appr.splitScheduledDateTime('not-a-date'), { date: '', time: '' });

assert.strictEqual(appr.buildRescheduleValue('2026-12-29', '09:15'), '2026-12-29 09:15');
assert.strictEqual(appr.buildRescheduleValue('2028-02-29', '23:59'), '2028-02-29 23:59', 'leap day accepted');
assert.strictEqual(appr.buildRescheduleValue('2026-02-29', '10:00'), null, 'non-leap Feb 29 rejected');
assert.strictEqual(appr.buildRescheduleValue('2026-02-30', '10:00'), null, 'impossible Feb 30 rejected');
assert.strictEqual(appr.buildRescheduleValue('2026-13-01', '10:00'), null, 'month 13 rejected');
assert.strictEqual(appr.buildRescheduleValue('2026-12-29', '24:00'), null, 'hour 24 rejected');
assert.strictEqual(appr.buildRescheduleValue('2026-12-29', '19:60'), null, 'minute 60 rejected');
assert.strictEqual(appr.buildRescheduleValue('', '19:00'), null, 'missing date rejected');
assert.strictEqual(appr.buildRescheduleValue('2026-12-29', ''), null, 'missing time rejected');
assert.strictEqual(appr.buildRescheduleValue('2026-12-29<script>', '19:00'), null, 'XSS string rejected');

// 9. UX #2: rescheduleModeForUser (RBAC & approval_type semantics aligned with backend social_reschedule_post)
var approverUser = { email: 'boss@example.org', role: 'approver', can_write: true };
var editorUser = { email: 'ed@example.org', role: 'editor', can_write: true };
var viewerUser = { email: 'view@example.org', role: 'viewer', can_write: false };

var selfRoutinePost = { status: 'scheduled', is_routine: 1, approval_type: 'self_routine', created_by: 'other@example.org' };
var ownApproverPost = { status: 'scheduled', is_routine: 0, approval_type: 'approver', created_by: 'ed@example.org' };
var otherApproverPost = { status: 'scheduled', is_routine: 0, approval_type: 'approver', created_by: 'other@example.org' };
var pendingPost = { status: 'pending_approval', is_routine: 0, approval_type: '', created_by: 'ed@example.org' };

assert.strictEqual(appr.rescheduleModeForUser(approverUser, selfRoutinePost), 'direct');
assert.strictEqual(appr.rescheduleModeForUser(approverUser, otherApproverPost), 'direct');
assert.strictEqual(appr.rescheduleModeForUser(editorUser, selfRoutinePost), 'direct', 'editor can directly reschedule routine self-approved post');
assert.strictEqual(appr.rescheduleModeForUser(editorUser, ownApproverPost), 'downgrade', 'editor rescheduling own approver-approved post downgrades to draft');
assert.strictEqual(appr.rescheduleModeForUser(editorUser, otherApproverPost), 'forbidden', 'editor cannot reschedule another user non-routine post');
assert.strictEqual(appr.rescheduleModeForUser(viewerUser, selfRoutinePost), 'forbidden', 'viewer cannot reschedule');
assert.strictEqual(appr.rescheduleModeForUser(approverUser, pendingPost), 'forbidden', 'non-scheduled post cannot use reschedule');

// 10. UX #2 review follow-up: isRescheduleTimeFuture & todayInTimeZone (strictly > now in site timezone)
var fixedNow = new Date('2027-01-02T06:50:15Z'); // 2027-01-02 14:50:15 Asia/Taipei
var fixedExactMin = new Date('2027-01-02T06:50:00Z'); // 2027-01-02 14:50:00 Asia/Taipei
var crossDayNow = new Date('2027-01-02T16:30:00Z'); // 2027-01-03 00:30:00 Asia/Taipei

assert.strictEqual(appr.todayInTimeZone(fixedNow, 'Asia/Taipei'), '2027-01-02');
assert.strictEqual(appr.todayInTimeZone(crossDayNow, 'Asia/Taipei'), '2027-01-03', 'cross-day UTC->Taipei date flips to Jan 3');

assert.strictEqual(appr.isRescheduleTimeFuture('2027-01-01 23:59', fixedNow, 'Asia/Taipei'), false, 'past date rejected');
assert.strictEqual(appr.isRescheduleTimeFuture('2027-01-02 14:49', fixedNow, 'Asia/Taipei'), false, '1 min past rejected');
assert.strictEqual(appr.isRescheduleTimeFuture('2027-01-02 14:50', fixedNow, 'Asia/Taipei'), false, 'same minute (15s past) rejected');
assert.strictEqual(appr.isRescheduleTimeFuture('2027-01-02 14:50', fixedExactMin, 'Asia/Taipei'), false, 'exact current minute (00s) rejected');
assert.strictEqual(appr.isRescheduleTimeFuture('2027-01-02 14:51', fixedNow, 'Asia/Taipei'), true, '1 min in future accepted');
assert.strictEqual(appr.isRescheduleTimeFuture('2027-01-03 00:30', crossDayNow, 'Asia/Taipei'), false, 'cross-day Taipei current minute rejected');
assert.strictEqual(appr.isRescheduleTimeFuture('2027-01-03 00:31', crossDayNow, 'Asia/Taipei'), true, 'cross-day Taipei +1 min accepted');
assert.strictEqual(appr.isRescheduleTimeFuture('2027-02-29 12:00', fixedNow, 'Asia/Taipei'), false, 'invalid calendar date rejected');
assert.strictEqual(appr.isRescheduleTimeFuture('', fixedNow, 'Asia/Taipei'), false, 'empty string rejected');
assert.strictEqual(appr.isRescheduleTimeFuture('2027-01-02 14:51', fixedNow, 'Invalid/Zone'), true, 'invalid timezone falls back cleanly to Asia/Taipei');

console.log('test_approval_queue.js: all assertions passed');
