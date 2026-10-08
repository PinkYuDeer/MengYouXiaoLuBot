const { test } = require('node:test');
const assert = require('node:assert/strict');
const T = require('../../src/web/model.js');
function room(mode = 'solo') {
  return { mode, players: Array.from({ length: 8 }, (_, i) => ({ id: `p${i}`, battletag: `Player${i}#100${i}` })), teams: [['p0','p1'],['p2','p3'],['p4','p5'],['p6','p7']], eliminations: [] };
}
test('no winner or phantom ranks before play', () => {
  const game = room(); assert.deepEqual(T.rankMap(game), {}); assert.equal(T.complete(game), false);
  assert.ok(T.results(game).every(player => player.points === null));
});
test('solo elimination reverses order and automatically identifies final survivor', () => {
  const game = room(); game.eliminations = ['p7','p6','p5','p4','p3','p2','p1'];
  assert.equal(T.complete(game), true);
  assert.deepEqual(T.results(game).map(player => player.points), [8,7,6,5,4,3,2,1]);
  assert.equal(T.rankMap(game).p0, 1);
  game.eliminations.pop(); assert.equal(T.rankMap(game).p0, undefined); assert.equal(T.complete(game), false);
});
test('overlay shares pair sum but retains individual points and ranks', () => {
  const game = room('overlay'); game.eliminations = ['p7','p6','p5','p4','p3','p2','p1'];
  const result = T.results(game);
  assert.deepEqual(result.map(p => p.points), [15,15,11,11,7,7,3,3]);
  assert.deepEqual(result.map(p => p.base), [8,7,6,5,4,3,2,1]);
  assert.deepEqual(result.map(p => p.pair), [1,1,2,2,3,3,4,4]);
});
test('doubles ranks four teams, not eight individuals', () => {
  const game = room('doubles'); game.eliminations = ['3','2','1'];
  assert.equal(T.complete(game), true);
  assert.deepEqual(T.results(game).map(p => p.points), [8,8,6,6,4,4,2,2]);
  assert.deepEqual(T.results(game).map(p => p.rank), [1,1,2,2,3,3,4,4]);
});
test('partial overlay does not invent missing teammate points', () => {
  const game = room('overlay'); game.eliminations = ['p7'];
  const result = T.results(game); assert.equal(result[7].base, 1); assert.equal(result[7].points, null);
});
test('user-supplied names escape markup and keep full numeric suffix', () => {
  assert.equal(T.escape('<img onerror="run()">&'), '&lt;img onerror=&quot;run()&quot;&gt;&amp;');
  assert.equal(T.shortName('TheViolinGuy#51276'), 'TheViolinGuy');
  assert.equal(T.initials('小鹿#1234'), '小');
});
