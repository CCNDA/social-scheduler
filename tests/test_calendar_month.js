/* W2 month-calendar helper tests (run: node tests/test_calendar_month.js) */
'use strict';
var assert = require('assert');
var path = require('path');
var cal = require(path.join(__dirname, '..', 'public', 'assets', 'calendar.js'));

function flat(grid) {
  return grid.reduce(function (acc, w) { return acc.concat(w); }, []);
}

// monthStartOf / addMonths
assert.strictEqual(cal.monthStartOf('2026-12-25'), '2026-12-01');
assert.strictEqual(cal.addMonths('2026-12-01', 1), '2027-01-01');
assert.strictEqual(cal.addMonths('2026-01-01', -1), '2025-12-01');
assert.strictEqual(cal.addMonths('2026-03-01', -12), '2025-03-01');
assert.strictEqual(cal.monthLabel('2026-12-01'), '2026 年 12 月');

// 2026-12: Dec 1 is Tuesday -> grid Mon 11/30 .. Sun 2027-01-03, 5 weeks
var dec = cal.buildMonthGrid('2026-12-01');
assert.strictEqual(dec.length, 5, 'Dec 2026 spans 5 Monday-first weeks');
dec.forEach(function (w) { assert.strictEqual(w.length, 7, 'each week has 7 days'); });
assert.strictEqual(dec[0][0].ymd, '2026-11-30');
assert.strictEqual(dec[0][0].inMonth, false);
assert.strictEqual(dec[0][1].ymd, '2026-12-01');
assert.strictEqual(dec[0][1].inMonth, true);
assert.strictEqual(dec[4][6].ymd, '2027-01-03');
assert.strictEqual(flat(dec).filter(function (d) { return d.inMonth; }).length, 31);

// 2021-02 starts Monday with 28 days -> exactly 4 weeks
var feb = cal.buildMonthGrid('2021-02-01');
assert.strictEqual(feb.length, 4);
assert.strictEqual(feb[0][0].ymd, '2021-02-01');
assert.strictEqual(feb[3][6].ymd, '2021-02-28');

// 2026-11 starts Sunday -> 6 weeks
var nov = cal.buildMonthGrid('2026-11-01');
assert.strictEqual(nov.length, 6);
assert.strictEqual(nov[0][6].ymd, '2026-11-01');
assert.strictEqual(nov[5][0].ymd, '2026-11-30');

// groupPostsByDay: groups by local date, sorts by time, skips unscheduled
var g = cal.groupPostsByDay([
  { id: 1, scheduled_at: '2026-12-25T19:00:00+08:00' },
  { id: 2, scheduled_at: '2026-12-25T09:00:00+08:00' },
  { id: 3, scheduled_at: '2026-12-26T12:00:00+08:00' },
  { id: 4, scheduled_at: null },
  { id: 5 }
]);
assert.deepStrictEqual(Object.keys(g).sort(), ['2026-12-25', '2026-12-26']);
assert.deepStrictEqual(g['2026-12-25'].map(function (p) { return p.id; }), [2, 1]);
assert.strictEqual(g['2026-12-26'].length, 1);

// Month toggle: entering from week view picks the month holding the week's Thursday;
// re-pressing while already in month view keeps the month (even after paging across a year boundary).
assert.strictEqual(cal.monthOnEnter('week', '2026-11-30', null), '2026-12-01');
assert.strictEqual(cal.monthOnEnter('week', '2026-12-28', null), '2026-12-01');
assert.strictEqual(cal.monthOnEnter('list', '2026-12-28', '2027-01-01'), '2026-12-01');
assert.strictEqual(cal.monthOnEnter('month', '2026-12-21', '2027-01-01'), '2027-01-01');
assert.strictEqual(cal.monthOnEnter('month', '2026-12-21', cal.addMonths('2026-12-01', 1)), '2027-01-01');

console.log('test_calendar_month.js: all assertions passed');
