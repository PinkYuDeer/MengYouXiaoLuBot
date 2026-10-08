/* Pure display helpers; all authoritative room state and settlement live on the server. */
(function (root) {
  "use strict";
  const MODES = {
    solo: { name: "八排单打", short: "单打", rule: "第 1–8 名依次获得 8–1 分", eyebrow: "SOLO BATTLEGROUNDS" },
    overlay: { name: "周日叠加", short: "叠加", rule: "个人名次计分，同组选手积分相加", eyebrow: "SUNDAY TOGETHER" },
    doubles: { name: "双打内战", short: "双打", rule: "四组依次获得 8 / 6 / 4 / 2 分，两人同享", eyebrow: "DUOS BATTLEGROUNDS" },
  };
  const STATUS = { waiting: "正在集结", playing: "比赛进行中", finished: "已完赛" };
  function escape(value) {
    return String(value ?? "").replace(/[&<>"']/g, ch => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[ch]));
  }
  function shortName(tag) { return String(tag || "").replace(/#[0-9]+$/, ""); }
  function initials(tag) { return Array.from(shortName(tag)).slice(0, 1).join("").toUpperCase() || "?"; }
  function time(value, full = false) {
    if (!value) return "尚未开始";
    const date = new Date(value);
    if (Number.isNaN(date.getTime())) return "—";
    return new Intl.DateTimeFormat("zh-CN", { timeZone: "Asia/Shanghai", ...(full ? { month: "2-digit", day: "2-digit" } : {}), hour: "2-digit", minute: "2-digit", hour12: false }).format(date);
  }
  function eliminationTargets(room) {
    return room.mode === "doubles" ? (room.teams || []).map((_, i) => String(i)) : room.players.map(p => p.id);
  }
  function rankMap(room) {
    const targets = eliminationTargets(room), order = room.eliminations || [], map = {};
    order.forEach((target, index) => { map[target] = targets.length - index; });
    if (targets.length > 1 && order.length === targets.length - 1) {
      const winner = targets.find(target => !order.includes(target));
      if (winner !== undefined) map[winner] = 1;
    }
    return map;
  }
  function complete(room) { return eliminationTargets(room).length > 1 && room.eliminations.length === eliminationTargets(room).length - 1; }
  function results(room) {
    const ranks = rankMap(room);
    if (room.mode === "doubles") {
      return (room.teams || []).flatMap((team, i) => team.map(id => ({ ...room.players.find(p => p.id === id), rank: ranks[String(i)], points: ranks[String(i)] ? 10 - 2 * ranks[String(i)] : null, base: ranks[String(i)] ? 10 - 2 * ranks[String(i)] : null, pair: i + 1 })));
    }
    const entries = room.players.map(player => ({ ...player, rank: ranks[player.id], base: ranks[player.id] ? 9 - ranks[player.id] : null, points: ranks[player.id] ? 9 - ranks[player.id] : null }));
    if (room.mode === "overlay") {
      (room.teams || []).forEach((team, i) => {
        const pair = entries.filter(entry => team.includes(entry.id));
        pair.forEach(entry => { entry.pair = i + 1; entry.points = pair.length === 2 && pair.every(p => p.base !== null) ? pair.reduce((total, p) => total + p.base, 0) : null; });
      });
    }
    return entries;
  }
  const api = { MODES, STATUS, escape, shortName, initials, time, eliminationTargets, rankMap, complete, results };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.Tavern = api;
})(typeof window !== "undefined" ? window : globalThis);
