(function () {
  "use strict";
  const T = window.Tavern, E = T.escape, app = document.getElementById("app");
  const modal = document.getElementById("modal"), toastEl = document.getElementById("toast");
  const state = { profile: null, rooms: [], room: null, demo: null, filter: "all", group: "all", busy: false, signature: "", epoch: 0 };
  let toastTimer, identityCallback = null, sceneCleanup = null;
  const GROUPS = ["2", "4", "3", "1", "6", "7", "0"];
  const CREATE_GROUPS = ["2", "4"];
  const DEMO_NAMES = ["云上听风", "暮色长歌", "青岚入梦", "星河拾光", "松间照影", "浮生若梦", "月下观澜", "清霜落笔", "南枝寄雪", "澄怀观道", "一枕星河", "远山含黛"];
  const LINKS = [
    ["①", "内战积分表", "单打赛季积分与排名", "https://www.kdocs.cn/l/ccdcw0YaJky1"],
    ["②", "双打积分表", "和搭子一起，走得更远", "https://www.kdocs.cn/l/ctJmXYLzlpRW"],
    ["③", "击杀日志", "高手对决，精彩留档", "https://www.kdocs.cn/l/csb4dTeRHyn5"],
    ["④", "赛事计分板", "赛事成绩一览", "https://www.kdocs.cn/l/cmqxnjUEWCiJ"],
    ["⑤", "礼物清单", "奖励与兑换信息", "https://www.kdocs.cn/l/cm4q2xREVpCj"],
    ["⑥", "赛事手册合集", "赛前先来翻一翻", "https://www.kdocs.cn/l/caIxutGvzuAr"],
    ["⑦", "记账本", "社群账目公开查阅", "https://www.kdocs.cn/l/cekQDLEjT533"],
    ["⑧", "开车统计", "谢谢每一位带队的朋友", "https://www.kdocs.cn/l/cun2xEU3DufJ"],
  ];
  function route() {
    const hash = location.hash.slice(2) || "home", [path, query = ""] = hash.split("?");
    const shortCode = new URLSearchParams(location.search).get("r");
    if (!location.hash && shortCode) return { page: "car", id: shortCode.trim().toUpperCase(), section: null };
    const parts = path.split("/");
    return { page: ["home", "hall", "history", "car", "demo"].includes(parts[0]) ? parts[0] : "home", id: parts[1], section: new URLSearchParams(query).get("section") };
  }
  function createDemoRoom() {
    const roster = Array.from({ length: DEMO_NAMES.length }, (_, index) => DEMO_NAMES[index]).sort(() => Math.random() - .5).slice(0, 8).map((name, index) => ({ id: `demo-player-${index + 1}`, battletag: `${name}#${1000 + Math.floor(Math.random() * 899000)}` }));
    return { id: "demo", code: "DEMO", title: "游客演示房间", group: "演示", mode: "solo", status: "waiting", captain_id: roster[0].id, captain_tag: roster[0].battletag, players: [], roster, teams: [], eliminations: [], demo_order: [], revision: 1, created_at: new Date().toISOString(), started_at: null, finished_at: null, result_text: "" };
  }
  function ensureDemoRoom() { if (!state.demo) state.demo = createDemoRoom(); return state.demo; }
  function demoTeams(room) {
    if (room.mode === "solo") return [];
    return room.teams?.length ? room.teams : Array.from({ length: 4 }, (_, index) => room.players.slice(index * 2, index * 2 + 2).map(player => player.id));
  }
  function demoResultText(room) {
    const ranks = T.rankMap(room), players = Object.fromEntries(room.players.map(player => [player.id, player])), order = T.eliminationTargets(room).sort((a, b) => ranks[a] - ranks[b]);
    const name = id => players[id]?.battletag || "演示玩家";
    if (room.mode === "overlay") return [`积分叠加日模板 游客演示 队长 ${room.captain_tag}`, ...demoTeams(room).map(team => `${name(team[0])} ${ranks[team[0]] ? 9 - ranks[team[0]] : "X"}  ${name(team[1])} ${ranks[team[1]] ? 9 - ranks[team[1]] : "X"}`), "@萌友小鹿机器人"].join("\n");
    if (room.mode === "doubles") return ["八排双打 游客演示", `队长 ${room.captain_tag}`, ...order.flatMap((group, rank) => demoTeams(room)[Number(group)].map(id => `第${["一", "二", "三", "四"][rank]}名：${name(id)}`)), "@萌友小鹿机器人"].join("\n");
    return ["八排内战 游客演示", `队长 ${room.captain_tag}`, ...order.map((id, rank) => `第${["一", "二", "三", "四", "五", "六", "七", "八"][rank]}名：${name(id)}`), "@萌友小鹿机器人"].join("\n");
  }
  function demoModeMarkup(room) {
    const mode = room.mode;
    return `<section class="page-wrap demo-mode-panel"><div class="panel"><div class="panel-heading"><div><p class="eyebrow">DEMO MODE</p><h2>切换演示积分模板</h2><p>仅影响这次演示，不会创建真实车次。叠加模式按周日模板，双打模式按四组积分。</p></div><select data-demo-mode aria-label="演示积分模式"><option value="solo" ${mode === "solo" ? "selected" : ""}>八排单打</option><option value="overlay" ${mode === "overlay" ? "selected" : ""}>周日叠加</option><option value="doubles" ${mode === "doubles" ? "selected" : ""}>双打内战</option></select></div></div></section>`;
  }
  function demoCopyMarkup(room) {
    return `<section class="page-wrap demo-copy-panel"><div class="panel"><div class="panel-heading"><div><p class="eyebrow">COPY THE DEMO REPORT</p><h2>一键复制积分消息</h2><p>可切换单打、周日叠加或双打后重新演示；这段消息仅供体验。</p></div></div><textarea id="demo-result-text" class="result-text" readonly spellcheck="false">${E(room.result_text || demoResultText(room))}</textarea><div class="panel-actions"><button class="button primary" data-action="demo-copy-result">复制演示积分消息 ↗</button><button class="button" data-action="demo-reset">从头开始演示 ↻</button></div></div></section>`;
  }
  function demoTeamCard(room, team, index, rank) {
    const clickable = room.status === "playing" && !rank, undoable = room.status === "playing" && rank > 1;
    const action = clickable ? `data-action="demo-eliminate" data-target="${index}"` : undoable ? `data-action="demo-undo" data-target="${index}"` : 'data-action="card-noop"';
    const stateMarkup = clickable ? `<span class="player-state"><span class="state-default">仍在场上</span><span class="state-hover">点击整组登记出局 ↘</span></span>` : `<span class="player-state">${rank === 1 ? "本组胜者" : rank ? `第 ${rank} 组 · 点击撤回` : "仍在场上"}</span>`;
    return `<button type="button" class="player-card team-card seat-color-${index} ${rank === 1 ? "winner" : rank ? "out" : ""} ${clickable || undoable ? "elimination-target" : ""}" ${action} aria-label="第${index + 1}组，${team.map(id => E(room.players.find(player => player.id === id)?.battletag || "演示玩家")).join("、")}"><span class="team-label">TEAM ${String(index + 1).padStart(2, "0")}</span><span class="avatar">Ⅱ</span>${team.map(id => `<span class="team-member">${E(room.players.find(player => player.id === id)?.battletag || "演示玩家")}</span>`).join("")}${stateMarkup}</button>`;
  }
  function demoPlayerCard(room, player, index, rank) {
    if (!player) return `<div class="player-card empty"><span class="seat-number">${String(index + 1).padStart(2, "0")}</span><span class="avatar">＋</span><span class="player-name">等待模拟玩家</span><span class="player-state">点击上方一键入座</span></div>`;
    const undoable = room.status === "playing" && rank > 1, clickable = room.status === "playing" && !rank;
    const action = clickable ? `data-action="demo-eliminate" data-target="${E(player.id)}"` : undoable ? `data-action="demo-undo" data-target="${E(player.id)}"` : 'data-action="card-noop"';
    const stateText = rank === 1 ? "最后的胜者" : rank ? undoable ? `第 ${rank} 名 · 点击撤回` : `第 ${rank} 名 · 已出局` : "已入座";
    const stateMarkup = clickable ? `<span class="player-state"><span class="state-default">仍在场上</span><span class="state-hover">点击登记出局 ↘</span></span>` : `<span class="player-state">${stateText}</span>`;
    return `<button type="button" class="player-card seat-color-${index % 8} ${rank === 1 ? "winner" : rank ? "out" : ""} ${clickable || undoable ? "elimination-target" : ""}" ${action} aria-label="${E(player.battletag)}${rank ? undoable ? `，第${rank}名，点击撤回出局` : `，第${rank}名` : clickable ? "，点击登记出局" : "，已入座"}"><span class="seat-number">${String(index + 1).padStart(2, "0")}</span>${rank ? `<span class="rank-stamp">${rank === 1 ? "01" : String(rank).padStart(2, "0")}</span>` : `<span class="avatar">${E(T.initials(player.battletag))}</span>`}<span class="player-name">${E(T.shortName(player.battletag))}</span><span class="player-tag">#${E(player.battletag.split("#").pop())}</span>${stateMarkup}</button>`;
  }
  function demoSettledMarkup(room) {
    const entries = T.results(room).sort((a, b) => a.rank - b.rank);
    return `<div class="page-wrap"><div class="breadcrumb"><a href="#/home">小酒馆</a><span>/</span><span>游客演示</span></div><div class="page-heading"><div><p class="eyebrow">GUEST DEMO / COMPLETE</p><h1>演示结算，<em>完成啦。</em></h1><p class="description">以下内容只用于体验，不会写入真实车次或积分表。</p></div></div><div class="settlement-layout"><section class="panel"><div class="panel-heading"><div><p class="eyebrow">THE DEMO RESULTS</p><h2>本局名次</h2><p>你刚刚完成了一次完整的出局登记流程。</p></div></div><table class="results-table"><thead><tr><th>名次</th><th>指挥官</th><th>演示积分</th></tr></thead><tbody>${entries.map(player => `<tr><td>${String(player.rank).padStart(2, "0")}</td><td>${E(T.shortName(player.battletag))} <span class="tag-suffix">#${E(player.battletag.split("#").pop())}</span></td><td>${player.points}</td></tr>`).join("")}</tbody></table><p class="copy-note">演示房间不会上传在线文档，也不会进入真实排行榜。</p><button class="button primary full" data-action="demo-reset">从头开始演示 ↻</button></section><section class="panel"><div class="panel-heading"><div><p class="eyebrow">WHAT YOU JUST TRIED</p><h2>从入座到结算</h2><p>游客可以重复体验完整流程。</p></div></div><ol class="steps demo-steps"><li><span class="step-number">01</span><div><b>一键模拟 8 人上车</b><small>快速查看满员状态</small></div></li><li><span class="step-number">02</span><div><b>游客下一步</b><small>开始对局并模拟出局</small></div></li><li><span class="step-number">03</span><div><b>点击从头开始</b><small>重新体验，不保留演示数据</small></div></li></ol></section></div></div>`;
  }
  function demoMarkup(room) {
    const ranks = T.rankMap(room), done = T.complete(room), full = room.players.length === 8;
    const waiting = room.status === "waiting", teams = demoTeams(room), demoOrder = room.demo_order?.length ? room.demo_order : T.eliminationTargets(room), nextTarget = demoOrder.find(target => !room.eliminations.includes(target)), nextPlayer = room.mode === "doubles" ? (nextTarget === undefined ? -1 : Number(nextTarget)) : room.players.find(player => player.id === nextTarget);
    const nextAction = waiting ? "demo-start" : done ? "demo-finish" : "demo-next";
    const nextAvailable = room.mode === "doubles" ? nextPlayer >= 0 : Boolean(nextPlayer);
    const nextText = room.mode === "doubles" ? `第 ${nextPlayer >= 0 ? nextPlayer + 1 : "下一"} 组` : nextPlayer ? T.shortName(nextPlayer.battletag) : "下一位";
    const nextLabel = waiting ? "游客下一步：开始本局 →" : done ? "完赛结算 →" : `游客下一步：登记 ${nextText} 出局 →`;
    const lineup = room.mode === "doubles" && !waiting ? teams.map((team, index) => demoTeamCard(room, team, index, ranks[String(index)])).join("") : Array.from({ length: 8 }, (_, index) => demoPlayerCard(room, room.players[index], index, ranks[room.players[index]?.id])).join("");
    return `<div class="page-wrap demo-room"><div class="breadcrumb"><a href="#/home">小酒馆</a><span>/</span><span>游客演示</span></div><div class="page-heading"><div><p class="eyebrow">GUEST DEMO / NO LOGIN REQUIRED</p><h1>游客演示<em>房间。</em></h1><p class="description">这里的操作不会写入真实车次、积分或在线文档，可以放心体验。</p></div><a class="button" href="#/hall">返回内战大厅 ↗</a></div>${progress(room)}<div class="demo-notice"><span>✦</span><div><b>演示模式</b><p>不需要登录。点击按钮模拟上车、开局、登记出局和完赛。</p></div></div><div class="match-layout"><section class="panel"><div class="panel-heading"><div><p class="eyebrow">${waiting ? "TAKE YOUR DEMO SEAT" : "ONE BY ONE, TO THE FINISH"}</p><h2>${waiting ? full ? "人齐了，准备出发。" : "先模拟几位伙伴。" : done ? "名次已齐，漂亮的演示。" : `下一位，第 ${room.mode === "doubles" ? 4 - room.eliminations.length : 8 - room.eliminations.length} 名。`}</h2><p>${waiting ? "一键加入 8 名演示玩家，然后游客可以继续下一步。" : done ? "点击完赛进入演示结算页。" : "悬浮或点击卡片登记出局，也可以用右侧游客下一步。"}</p></div><span class="counter">${waiting ? room.players.length + " / 8 已上车" : Object.keys(ranks).length + " / " + (room.mode === "doubles" ? "4 组" : "8 人") + " 已登记"}</span></div><div class="lineup">${lineup}</div><div class="panel-actions"><button class="button primary" data-action="${nextAction}" ${waiting && !full || room.status === "playing" && !done && !nextAvailable ? "disabled" : ""}>${nextLabel}</button>${waiting ? `<button class="button" data-action="demo-join" ${full ? "disabled" : ""}>一键模拟 8 人上车 ↗</button>` : `<button class="button" data-action="demo-reset">从头开始 ↶</button>`}</div></section><aside class="panel side-panel"><div><p class="aside-title">DEMO FLOW</p><h3>游客也能走完整流程。</h3><p>不需要填写战网 ID，不会触发真实接口。每一步都可以重新开始。</p></div><div><hr><p class="aside-title">THIS DEMO</p><h3>${T.MODES[room.mode].name}</h3><p>${T.MODES[room.mode].rule}。</p><p>红色悬浮态表示这张卡片可以登记出局；灰色卡片可以点击撤回。</p></div></aside></div></div>`;
  }
  function demoAction(action, target) {
    const room = ensureDemoRoom();
    if (action === "demo-reset") state.demo = createDemoRoom();
    else if (action === "demo-mode" && ["solo", "overlay", "doubles"].includes(target) && room.status === "waiting") { room.mode = target; room.eliminations = []; room.demo_order = []; room.teams = target === "solo" ? [] : Array.from({ length: 4 }, (_, index) => room.players.slice(index * 2, index * 2 + 2).map(player => player.id)); }
    else if (action === "demo-join") { room.players = room.roster.map(player => ({ ...player })); room.teams = room.mode === "solo" ? [] : Array.from({ length: 4 }, (_, index) => room.players.slice(index * 2, index * 2 + 2).map(player => player.id)); }
    else if (action === "demo-start" && room.players.length === 8) { room.status = "playing"; room.started_at = new Date().toISOString(); room.demo_order = [...T.eliminationTargets(room)].sort(() => Math.random() - .5).slice(0, T.eliminationTargets(room).length - 1); }
    else if (action === "demo-eliminate" && room.status === "playing" && !room.eliminations.includes(target) && room.eliminations.length < 7) room.eliminations.push(target);
    else if (action === "demo-undo") room.eliminations = room.eliminations.filter(id => id !== target);
    else if (action === "demo-next" && room.status === "playing" && room.eliminations.length < T.eliminationTargets(room).length - 1) { const next = (room.demo_order?.length ? room.demo_order : T.eliminationTargets(room)).find(targetId => !room.eliminations.includes(targetId)); if (next !== undefined) room.eliminations.push(next); }
    else if (action === "demo-finish" && room.status === "playing" && T.complete(room)) { room.status = "finished"; room.finished_at = new Date().toISOString(); room.result_text = demoResultText(room); }
    else if (action === "demo-copy-result") return copy(room.result_text || demoResultText(room), "演示积分消息已复制。", document.getElementById("demo-result-text"));
    room.revision += 1; render();
  }
  function toast(message, error = false) {
    clearTimeout(toastTimer); toastEl.textContent = message; toastEl.classList.toggle("error", error); toastEl.hidden = false;
    toastTimer = setTimeout(() => { toastEl.hidden = true; }, error ? 6500 : 4000);
  }
  function connection(ok) {
    const el = document.getElementById("connection-status");
    el.classList.toggle("offline", !ok); el.textContent = ok ? "已连接 · 房间每 2 秒同步" : "连接中断 · 将自动重试";
  }
  async function api(path, body, method = "GET") {
    const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 10000);
    const basePath = location.pathname === "/meng" || location.pathname.startsWith("/meng/") ? "/meng" : "";
    const requestPath = basePath && path.startsWith("/api/") ? `${basePath}${path}` : path;
    try {
      const response = await fetch(requestPath, { method, credentials: "same-origin", cache: "no-store", signal: controller.signal, ...(body === undefined ? {} : { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }) });
      const data = await response.json(); connection(true);
      if (!response.ok) { const error = new Error(data.error || "操作未成功，请重试"); error.status = response.status; throw error; }
      return data;
    } catch (error) {
      if (!error.status) { connection(false); throw new Error("连接不到酒馆服务。请检查网络或确认服务已启动。"); }
      throw error;
    } finally { clearTimeout(timer); }
  }
  function updateIdentity() {
    const button = document.getElementById("identity-button");
    button.innerHTML = state.profile ? `${E(state.profile.battletag)} <span aria-hidden="true">⌄</span>` : '登记战网 ID <span aria-hidden="true">↗</span>';
    button.setAttribute("aria-label", state.profile ? `当前身份 ${state.profile.battletag}，查看身份` : "登记战网 ID");
  }
  function external(url, content, className = "") { return `<a class="${className}" href="${E(url)}" target="_blank" rel="noopener noreferrer">${content}</a>`; }
  function homeMarkup() {
    const doorDepth = Array.from({ length: 14 }, (_, index) => `<span class="door-depth" style="--depth-step:${index + 1}"></span>`).join("");
    return `<section class="hero" id="tavern-entry" aria-label="滚动推开酒馆大门">
      <div class="hero-viewport">
        <div class="hero-background" aria-hidden="true"></div>
        <div class="door-stage" aria-hidden="true"><div class="door-leaf door-left">${doorDepth}<span class="door-back"></span><span class="door-face"></span></div><div class="door-leaf door-right">${doorDepth}<span class="door-back"></span><span class="door-face"></span></div></div>
        <div class="hero-welcome"><div class="hero-inner"><p class="eyebrow">MENGYOU TAVERN / AT THE HEARTH</p><h1>好久不见，<br>炉边<em>坐坐。</em></h1><p class="hero-description">这里有一群热爱炉石的朋友。<br>来一场内战，找一个搭子，<br>或只是聊聊今天的好牌。</p><div class="hero-actions"><button class="button primary large" data-action="enter-tavern">推门进酒馆 <span aria-hidden="true">↓</span></button><a class="button text" href="#/hall">直接进入内战 ↗</a><a class="button text" href="#/demo">游客演示 ↗</a></div></div></div>
        <div class="hero-inside" inert aria-hidden="true"><div class="hero-inner"><p class="eyebrow">THE HEARTH IS WARM</p><h1>炉火正旺，<br>牌桌<em>等你。</em></h1><p class="hero-description">八人一桌，高手与新朋友都欢迎。<br>从入座，到每一局结算，<br>小鹿已经替你准备好了。</p><div class="hero-actions"><a class="button primary large" href="#/hall">进入内战 <span aria-hidden="true">↗</span></a><button class="button text" data-action="view-community">认识一下小酒馆 ↓</button></div></div></div>
        <div class="hero-bottom"><div class="hero-facts"><span><strong>08</strong> 同场伙伴</span><span><strong>07</strong> 特色分群</span><span><strong>∞</strong> 炉边故事</span></div><button class="scroll-cue" data-action="enter-tavern"><span id="entry-caption">向下滚动 · 推开酒馆大门</span><span aria-hidden="true">↓</span></button></div>
      </div>
    </section>
    <div class="content-wrap">
      <section class="section" id="community"><div class="section-heading"><div><p class="eyebrow">01 / OUR TAVERN</p><h2>同一炉火，不同的相遇。</h2></div><p class="section-aside">从一局八排，到一场线下聚会。<br>总有一个地方，适合你入座。</p></div>
        <div class="intro-grid"><div class="intro-copy"><p>萌友小酒馆，是炉石传说玩家一起打牌、办比赛、交朋友的小天地。我们组织八排内战、双打比赛与趣味赛事，也把线上的热闹延续到线下。</p><p>无论你是刚踏进酒馆的新朋友，还是熟悉每个阵容的老队长，都可以找到自己的那张牌桌。</p></div><div class="intro-values"><div class="intro-value"><b>一起打牌</b><span>单打八排、双打搭子，随时接龙。</span></div><div class="intro-value"><b>一起进步</b><span>高手对决、赛事交流，把好局留下。</span></div><div class="intro-value"><b>一起热闹</b><span>活动、礼物和炉边的新故事。</span></div><div class="intro-value"><b>一起相遇</b><span>地区分群，让朋友不止在线上。</span></div></div></div>
      </section>
      <section class="section" id="groups"><div class="section-heading"><div><p class="eyebrow">02 / FIND YOUR TABLE</p><h2>七个分群，一间小酒馆。</h2></div><a class="button text" href="#/hall">找到今天的车 ↗</a></div>
        <div class="community-grid">
          <article class="community-card featured"><div><p class="community-index">02 / 04</p><h3>八排内战群</h3><p>单人模式专用牌桌，全天接龙、随时开黑。没有入群门槛；每双周清理不活跃成员。队长带大家出发，也有车夫红包等奖励。</p><div class="community-meta"><span>2 群 · 约 500 人</span><span>4 群 · 约 300 人</span></div></div><div><p class="eyebrow">A TABLE, ALWAYS OPEN</p><div class="community-stats"><div><b>40–70</b><span>日均对局 / 场</span></div><div><b>3000+</b><span>建群 70 天内战记录</span></div></div><a class="button primary" style="margin-top:25px" href="#/hall">进入内战大厅 ↗</a></div></article>
          <article class="community-card"><p class="community-index">01</p><h3>主群 · 核心总群</h3><p>赛事、高手击杀局与活动抽奖都在这里。聚集炉石高手，也是唯一设有进入门槛的群聊。</p><div class="community-meta"><span>约 300 人</span><span>有入群门槛</span></div></article>
          <article class="community-card"><p class="community-index">03</p><h3>双打群 · 找到搭子</h3><p>组织双打内战与比赛，交流配合和打法。社群介绍时，双打天梯前十选手均在群内。</p><div class="community-meta"><span>约 200 人</span><span>双打爱好者</span></div></article>
          <article class="community-card"><p class="community-index">05</p><h3>深圳分群</h3><p>线下聚会、聚餐与比赛的起点。计划通过线下石力赛等活动，遇见更多同城朋友。</p><div class="community-meta"><span>约 15 人</span><span>暂不清理成员</span></div></article>
          <article class="community-card"><p class="community-index">06</p><h3>京津冀分群</h3><p>把牌桌搬到线下。在聚会、聚餐和比赛中，认识屏幕另一头的炉石朋友。</p><div class="community-meta"><span>约 35 人</span><span>暂不清理成员</span></div></article>
        </div>
        <article class="management-strip"><div><p class="eyebrow">BEHIND THE HEARTH</p><h3>管理群 · 萌友内幕群</h3></div><p>约 15 位伙伴，统筹赛事、高手对决、抽奖、直播与 AI 技术研发。</p><span>长期招募管理</span></article><p class="muted-note">规模与对局数据来自提供的社群介绍，仅作参考；入群方式、活动及奖励以最新群公告为准。</p>
      </section>
      <section class="section" id="guide"><div class="section-heading"><div><p class="eyebrow">03 / FROM SEAT TO SCORE</p><h2>来一局，事情很简单。</h2></div><p class="section-aside">战网 ID 写全。<br>把组队的热闹，变成可查的记录。</p></div><div class="rules-layout"><ol class="steps"><li><span class="step-number">01</span><div><h3>登记身份，找到一辆车</h3><p>填写完整战网 ID（名字#数字）。点击上车；发起新车的人就是队长。满 8 人后，队员主动添加队长战网好友，在炉石内组队。</p></div></li><li><span class="step-number">02</span><div><h3>队长开始，大家登记出局</h3><p>从第 8 名开始，任何已入座玩家都可以点击选手卡片登记出局；点灰色出局卡可撤回。剩下的最后一人自动为第 1 名；双打按队伍出局。</p></div></li><li><span class="step-number">03</span><div><h3>确认完赛，复制到原群</h3><p>结算页生成完整战网 ID 的报分消息。复制并发到对应群，再在微信中真正 @ 萌友小鹿机器人。一车只报一次。</p></div></li></ol><aside class="notice-panel"><p class="eyebrow">A FEW HOUSE RULES</p><h3>留个好座位，也留个好习惯。</h3><p>上车后请按时参加；不参加了，开始前主动退车，别用改名字或撤回代替退出。报分错误及时在群内撤回或申请作废。</p><p>单打第 1–8 名获得 8–1 分；周日叠加同组两人积分相加；双打第 1–4 名两人同享 8 / 6 / 4 / 2 分。</p><p>内战记录也用于赛事资格与礼物活动，具体要求请查最新公告。</p><div class="reward-types"><span>炉石盲盒</span><span>定制卡牌</span><span>钥匙扣</span><span>键帽与手机壳</span></div><p>往季展示曾包含萨尔之锤、恩佐斯挂件等礼物；这里不代表本赛季的奖励承诺。</p></aside></div></section>
      <section class="section" id="resources"><div class="section-heading"><div><p class="eyebrow">04 / THE TAVERN SHELF</p><h2>还在忙吗？有空看看这个吧。</h2></div><p class="section-aside">说不定用得上。<br>比赛报名、语音开黑、群数据，一处收好。</p></div><div class="resource-banner">${external("https://www.kdocs.cn/l/cd07piM9bExq", '<div><strong>炉石萌友群比赛报名</strong><small>赛程之外，也许还有你的下一次冒险。</small></div><span class="external-arrow" aria-hidden="true">↗</span>', "resource-feature")}${external("https://kook.vip/AjPLGa", '<div><strong>萌友内战专用 KOOK 频道</strong><small>上车之前，先来语音里打个招呼。</small></div><span class="external-arrow" aria-hidden="true">↗</span>', "resource-feature")}</div><div class="resource-grid">${LINKS.map(([no, name, description, url]) => external(url, `<span class="resource-no">${no}</span><div><b>炉石萌友小酒馆【${name}】</b><small>${description}</small></div><span class="external-arrow" aria-hidden="true">↗</span>`, "resource-link")).join("")}</div></section>
    </div>`;
  }
  function roomCard(room) {
    const mine = room.players.some(p => isCurrentPlayer(p)), full = room.players.length === 8;
    const label = room.status === "finished" ? "查看结算" : mine ? "回到我的车" : room.status === "playing" ? "查看比赛" : full ? "查看满员车" : "上车 / 查看";
    return `<article class="room-card ${room.status}"><div class="room-top"><span class="room-code">${E(room.group)} 群 · 车 ${E(room.code)}</span><span class="status ${room.status}">${T.STATUS[room.status]}</span></div><h2>${E(room.title)}</h2><p class="room-meta">${T.MODES[room.mode].name} · ${T.time(room.created_at, true)} 发起</p><div class="room-players" aria-label="已入座 ${room.players.length} 人">${Array.from({ length: 8 }, (_, i) => `<span class="avatar ${room.players[i] ? `filled seat-color-${i % 8}` : ""}" ${room.players[i] ? `title="${E(room.players[i].battletag)}"` : ""}>${room.players[i] ? E(T.initials(room.players[i].battletag)) : "+"}</span>`).join("")}</div><div class="room-details"><span class="captain">队长 ${E(room.captain_tag)}</span><b>${room.players.length} / 8</b></div><a class="button ${room.status === "waiting" && !full ? "primary" : ""}" href="#/car/${E(room.id)}">${label}<span aria-hidden="true">↗</span></a></article>`;
  }
  function hallMarkup(history = false) {
    const rooms = state.rooms.filter(room => history || state.filter === "all" || (state.filter === "waiting" ? room.status === "waiting" : state.filter === "playing" ? room.status === "playing" : room.mode === state.filter));
    return `<div class="page-wrap"><div class="page-heading"><div><p class="eyebrow">${history ? "THE ARCHIVE / EVERY GAME COUNTS" : "THE LOBBY / FIND YOUR PARTY"}</p><h1>${history ? "每一场，<em>都有故事。</em>" : "好局，从<em>入座开始。</em>"}</h1><p class="description">${history ? "完赛的车次会留在这里。回看名次、积分和那条完整的报分消息。" : "看看正在集结的伙伴。找到一辆车，或由你发起下一场内战。"}</p></div><div class="heading-actions">${history ? '<a class="button primary" href="#/hall">返回内战大厅 ↗</a>' : '<button class="button primary" data-action="create">创建发车 <span aria-hidden="true">＋</span></button>'}</div></div><div class="hall-toolbar"><div class="tabs" aria-label="车次筛选">${(history ? [["all", "完赛记录"]] : [["all", "全部车次"], ["waiting", "等待上车"], ["playing", "比赛中"], ["doubles", "双打"]]).map(([filter, label]) => `<button class="tab ${state.filter === filter || history ? "active" : ""}" data-filter="${filter}" aria-pressed="${state.filter === filter || history}">${label}</button>`).join("")}</div><div class="toolbar-right"><span>${rooms.length} 辆车</span><select id="group-filter" aria-label="筛选来源群"><option value="all">全部群</option>${GROUPS.map(group => `<option value="${group}" ${state.group === group ? "selected" : ""}>${group === "0" ? "管理群" : group + " 群"}</option>`).join("")}</select><button class="icon-button" data-action="refresh" aria-label="刷新房间">↻</button></div></div><div class="room-grid">${rooms.length ? rooms.map(roomCard).join("") : `<section class="empty-state"><span class="empty-symbol" aria-hidden="true">${history ? "✧" : "＋"}</span><h2>${history ? "故事还没有写到这里。" : "牌桌已经准备好了。"}</h2><p>${history ? "完赛后，房间会自动来到这里。" : "目前没有符合筛选的车。也许下一位队长，就是你。"}</p>${history ? '<a class="button" href="#/hall">去内战大厅</a>' : '<button class="button primary" data-action="create">发起第一辆车 ↗</button>'}</section>`}</div><p class="hall-footnote"><span aria-hidden="true">✦</span>房间数据由服务器保存，多人可同时进入。每 2 秒同步一次；开始由队长发起，出局登记和完赛可由所有入座玩家共同确认。${history ? "" : " 报名后若有事，请在开始前退车。"}</p></div>`;
  }
  function pairs(room) {
    if (room.teams.length) return room.teams;
    return room.players.length === 8 && room.mode !== "solo" ? Array.from({ length: 4 }, (_, i) => room.players.slice(i * 2, i * 2 + 2).map(p => p.id)) : [];
  }
  function isCurrentPlayer(player) {
    return Boolean(player && state.profile && (player.id === state.profile.id || player.battletag?.toLocaleLowerCase() === state.profile.battletag?.toLocaleLowerCase()));
  }
  function nameById(room, id) { return room.players.find(p => p.id === id)?.battletag || "—"; }
  function playerCard(room, player, index, canControl, rank) {
    if (!player) {
      const joinable = room.status === "waiting" && !room.players.some(p => isCurrentPlayer(p));
      return joinable ? `<button type="button" class="player-card empty join-seat" data-action="join" aria-label="空座位，点击上车"><span class="seat-number">${String(index + 1).padStart(2, "0")}</span><span class="avatar">＋</span><span class="player-name">点击入座</span><span class="player-state">还有一个好座位</span></button>` : `<div class="player-card empty"><span class="seat-number">${String(index + 1).padStart(2, "0")}</span><span class="avatar">＋</span><span class="player-name">等待伙伴</span><span class="player-state">还有一个好座位</span></div>`;
    }
    const target = player.id, clickable = room.status === "playing" && !rank;
    const waiting = room.status === "waiting", mine = state.profile?.id && room.players.some(item => isCurrentPlayer(item));
    const pending = (room.swap_requests || []).some(request => (request.requester_id === state.profile?.id || request.requester_tag?.toLocaleLowerCase() === state.profile?.battletag?.toLocaleLowerCase()) && request.target_id === target);
    const kickable = waiting && canControl && player.id !== room.captain_id;
    const undoable = room.status === "playing" && rank > 1;
    const canRequestSwap = waiting && mine && !canControl && !isCurrentPlayer(player) && !pending;
    const action = clickable ? `data-action="eliminate" data-target="${E(target)}"` : undoable ? `data-action="undo" data-target="${E(target)}"` : kickable ? `data-action="kick-player" data-target="${E(target)}"` : 'data-action="card-noop"';
    const stateText = rank === 1 ? "最后的胜者" : rank ? undoable ? canControl ? `第 ${rank} 名 · 点击撤回` : `第 ${rank} 名 · 登录后可撤回` : `第 ${rank} 名 · 已出局` : room.status === "playing" ? clickable ? "仍在场上" : "仍在场上" : player.id === state.profile?.id ? "你已上车" : kickable ? "点击移出队员" : pending ? "等待对方确认换座" : canRequestSwap ? "点击下方换座" : "已上车";
    const stateMarkup = clickable ? `<span class="player-state"><span class="state-default">仍在场上</span><span class="state-hover">${canControl ? "点击登记出局 ↘" : "点击登记出局 · 需登录"}</span></span>` : `<span class="player-state">${stateText}</span>`;
    const cardAction = canRequestSwap ? `<span class="card-action" role="button" tabindex="0" data-action="request-swap" data-target="${E(target)}">换座</span>` : "";
    const copyAction = waiting ? "" : `<span class="player-copy" role="button" tabindex="0" data-action="copy-player" data-player="${E(player.battletag)}" title="点击复制完整战网 ID">${E(player.battletag)}<small>点击复制</small></span>`;
    return `<button type="button" class="player-card seat-color-${index % 8} ${player.id === room.captain_id ? "captain" : ""} ${rank === 1 ? "winner" : rank ? "out" : ""} ${clickable || undoable ? "elimination-target" : ""} ${canRequestSwap || kickable ? "swap-target" : ""}" ${action} aria-label="${E(player.battletag)}${rank ? undoable ? canControl ? `，第${rank}名，点击撤回出局` : `，第${rank}名，登录后可撤回出局` : `，第${rank}名` : clickable ? canControl ? "，点击登记出局" : "，点击登记出局，需先登录" : kickable ? "，点击移出队员" : canRequestSwap ? "，点击下方换座" : "，已上车"}"><span class="seat-number">${String(index + 1).padStart(2, "0")}</span>${player.id === room.captain_id ? '<span class="captain-badge">队长</span>' : ""}${rank ? `<span class="rank-stamp">${rank === 1 ? "01" : String(rank).padStart(2, "0")}</span>` : `<span class="avatar">${E(T.initials(player.battletag))}</span>`}<span class="player-name">${E(T.shortName(player.battletag))}</span><span class="player-tag">#${E(player.battletag.split("#").pop())}</span>${stateMarkup}${cardAction}${copyAction}</button>`;
  }
  function teamCard(room, team, index, canControl, rank) {
    const clickable = !rank, undoable = rank > 1;
    const action = clickable ? `data-action="eliminate" data-target="${index}"` : undoable ? `data-action="undo" data-target="${index}"` : "disabled";
    const stateMarkup = clickable ? `<span class="player-state"><span class="state-default">仍在场上</span><span class="state-hover">${canControl ? "点击整组登记出局 ↘" : "点击整组登记 · 需登录"}</span></span>` : `<span class="player-state">${rank === 1 ? "本局胜者" : rank ? undoable ? canControl ? `第 ${rank} 名 · 点击撤回` : `第 ${rank} 名 · 登录后可撤回` : `第 ${rank} 名 · 已出局` : "仍在场上"}</span>`;
    return `<button type="button" class="player-card team-card seat-color-${index} ${rank === 1 ? "winner" : rank ? "out" : ""} ${clickable || undoable ? "elimination-target" : ""}" ${action} aria-label="第${index + 1}组 ${E(team.map(id => nameById(room, id)).join('、'))}${rank ? undoable ? canControl ? `，第${rank}名，点击撤回出局` : `，第${rank}名，登录后可撤回出局` : `，第${rank}名` : '，登记出局'}"><span class="team-label">TEAM ${String(index + 1).padStart(2, "0")}</span>${rank ? `<span class="rank-stamp">${String(rank).padStart(2, "0")}</span>` : '<span class="avatar">Ⅱ</span>'}${team.map(id => `<span class="team-member">${E(nameById(room, id))}</span>`).join("")}${stateMarkup}</button>`;
  }
  function progress(room) {
    const stages = ["集结上车", "出局登记", "完赛结算"], index = room.status === "waiting" ? 0 : room.status === "playing" ? 1 : 2;
    return `<ol class="progress-steps" aria-label="车次进度">${stages.map((label, i) => `<li class="${i === index ? "current" : i < index ? "done" : ""}" ${i === index ? 'aria-current="step"' : ""}><span class="step-number">${i < index ? "✓" : "0" + (i + 1)}</span>${label}</li>`).join("")}</ol>`;
  }
  function matchHeader(room) {
    return `<div class="breadcrumb"><a href="${room.status === "finished" ? "#/history" : "#/hall"}">${room.status === "finished" ? "历史房间" : "内战大厅"}</a><span>/</span><span>${E(room.group)} 群 · 车 ${E(room.code)}</span></div><div class="page-heading"><div><p class="eyebrow">${T.MODES[room.mode].eyebrow}</p><h1>${E(room.title)}</h1><div class="match-meta"><span class="status ${room.status}">${T.STATUS[room.status]}</span><span class="id">${E(room.group)} 群 · 车 ${E(room.code)}</span><span>队长 ${E(room.captain_tag)}</span><span>${T.time(room.created_at, true)} 发起</span></div></div><button class="button" data-action="share-room">复制房间链接 ↗</button></div>${progress(room)}`;
  }
  function swapRequestsMarkup(room) {
    if (room.status !== "waiting" || !state.profile) return "";
    const requests = room.swap_requests || [], tag = state.profile.battletag?.toLocaleLowerCase(), incoming = requests.filter(request => request.target_id === state.profile.id || request.target_tag?.toLocaleLowerCase() === tag), outgoing = requests.filter(request => request.requester_id === state.profile.id || request.requester_tag?.toLocaleLowerCase() === tag);
    if (!incoming.length && !outgoing.length) return "";
    return `<div class="swap-requests"><p class="aside-title">SEAT REQUESTS</p>${incoming.map(request => `<div class="swap-request"><p><b>${E(request.requester_tag)}</b> 想和你交换座位。</p><div class="swap-request-actions"><button class="button primary" data-action="respond-swap" data-request-id="${E(request.id)}" data-target="accept">同意换座</button><button class="button" data-action="respond-swap" data-request-id="${E(request.id)}" data-target="reject">拒绝</button></div></div>`).join("")}${outgoing.map(request => `<div class="swap-request muted-request"><p>已向 <b>${E(request.target_tag)}</b> 发出换座请求，等待对方同意。</p><button class="button" data-action="cancel-swap" data-request-id="${E(request.id)}">撤回请求</button></div>`).join("")}</div>`;
  }
  function playingMarkup(room) {
    const captain = state.profile?.id === room.captain_id, waiting = room.status === "waiting";
    // A refreshed browser session receives a new profile id.  The API deliberately
    // allows the same BattleTag to continue managing its own waiting room.
    const sameCaptain = Boolean(state.profile?.battletag && room.captain_tag
      && state.profile.battletag.toLocaleLowerCase() === room.captain_tag.toLocaleLowerCase());
    const captainIdentity = captain || (waiting && sameCaptain);
    const canCancel = waiting && (captain || sameCaptain);
    const mine = room.players.some(p => isCurrentPlayer(p)), full = room.players.length === 8;
    const waitingControls = captainIdentity
      ? `<p>${full ? "确认战网好友与分组后，开始本局。" : "再等 " + (8 - room.players.length) + " 位朋友，满 8 人才能开始。"}</p><button class="button primary" data-action="start" ${full ? "" : "disabled"}>开始本局 →</button>`
      : sameCaptain
        ? "<p>你是这辆车的队长身份，可以继续管理这辆等待中的车。</p>"
        : mine
          ? '<p>你已经在车上了。开始前可以主动退出。</p><button class="button" data-action="leave">退出这辆车</button>'
          : `<p>${full ? "这辆车满员了，看看其他牌桌吧。" : "还有 " + (8 - room.players.length) + " 个座位。"}</p><button class="button primary" data-action="join" ${full ? "disabled" : ""}>确认上车 ＋</button>`;
    const ranks = T.rankMap(room), done = T.complete(room), teams = pairs(room);
    const nextRank = (room.mode === "doubles" ? 4 : 8) - room.eliminations.length;
    const playingControls = mine ? `<p>所有已入座玩家都可以登记出局；点击灰色出局卡可撤回。</p><button class="button" data-action="undo" ${room.eliminations.length ? "" : "disabled"}>撤销最近一步 ↶</button><button class="button primary" data-action="finish" ${done ? "" : "disabled"}>确认完赛 →</button>` : '<p>只有已入座玩家可以登记出局和确认完赛。</p>';
    return `<div class="page-wrap">${matchHeader(room)}<div class="match-layout"><section class="panel"><div class="panel-heading"><div><p class="eyebrow">${waiting ? "TAKE YOUR SEAT" : "ONE BY ONE, TO THE FINISH"}</p><h2>${waiting ? full ? "人齐了，准备出发。" : "八张座位，等你入席。" : done ? "名次已齐，漂亮的好局。" : `下一位，第 ${nextRank} 名。`}</h2><p>${waiting ? "第一个入座的人是队长。比赛在炉石客户端进行。" : done ? "最后一位自动登记为胜者。所有入座玩家都可以确认完赛。" : room.mode === "doubles" ? "按出局先后点击队伍，从第 4 名开始。最后一组自动为胜者。" : "按出局先后点击选手，从第 8 名开始。最后一人自动为胜者。"}</p></div><span class="counter">${waiting ? room.players.length + " / 8 已上车" : Object.keys(ranks).length + " / " + (room.mode === "doubles" ? "4 组" : "8 人") + " 已登记"}</span></div><div class="lineup">${room.mode === "doubles" && !waiting ? teams.map((team, i) => teamCard(room, team, i, mine, ranks[String(i)])).join("") : Array.from({ length: 8 }, (_, i) => playerCard(room, room.players[i], i, waiting ? captainIdentity : mine, ranks[room.players[i]?.id])).join("")}</div><div class="panel-actions">${swapRequestsMarkup(room)}${waiting ? waitingControls : playingControls}</div></section><aside class="panel side-panel"><div><p class="aside-title">THE CAPTAIN</p><h3>${captainIdentity ? "这一车，你来带队。" : "先和队长打个招呼。"}</h3><p class="captain-info">${E(room.captain_tag)}</p><p>队员请在游戏中主动添加队长战网好友。${captainIdentity ? "你可以继续管理这辆等待中的车。" : "开始由队长发起；出局登记和完赛由所有入座玩家共同确认。"}</p>${canCancel ? '<button class="button danger" data-action="confirm-cancel">取消发车</button>' : ""}</div><div><hr><p class="aside-title">THIS GAME</p><h3>${T.MODES[room.mode].name}</h3><p>${T.MODES[room.mode].rule}。</p><p>${room.mode === "doubles" ? "周日双打不叠加，仍按日常双打规则。" : room.mode === "overlay" ? "出局登记仍按个人进行，结算时自动把同组分数相加。" : "名次越靠前，获得的积分越多。"}</p></div>${teams.length ? `<div class="pair-section"><hr><p class="aside-title">${room.teams.length ? "本局分组" : "满员预分组"}</p><ul class="pair-list">${teams.map((team, i) => `<li><b>第 ${i + 1} 组</b>${team.map(id => `<span>${E(nameById(room, id))}</span>`).join("")}</li>`).join("")}</ul>${captainIdentity && waiting ? '<button class="button" data-action="shuffle">随机重新分组 ↻</button>' : ""}</div>` : ""}${!waiting && room.eliminations.length ? `<div class="pair-section"><hr><p class="aside-title">刚刚的出局记录</p><ol class="recent-events">${room.eliminations.slice(-4).map((id, index) => `<li><span>${E(room.mode === "doubles" ? room.teams[Number(id)].map(pid => T.shortName(nameById(room, pid))).join(" / ") : nameById(room, id))}</span><b>第 ${nextRank + room.eliminations.slice(-4).length - index} 名</b></li>`).join("")}</ol></div>` : ""}</aside></div></div>`;
  }
  function settledMarkup(room) {
    const entries = T.results(room).sort((a, b) => a.rank - b.rank || (a.pair || 0) - (b.pair || 0));
    return `<div class="page-wrap">${matchHeader(room)}<div class="settlement-summary"><p>这一局的队长<strong>${E(room.captain_tag)}</strong></p><p>结算规则<strong>${T.MODES[room.mode].name}</strong></p><p>完赛时间<strong>${T.time(room.finished_at, true)}</strong></p><p>总登记积分<strong>${entries.reduce((sum, p) => sum + p.points, 0)} 分</strong></p></div><div class="settlement-layout"><section class="panel"><div class="panel-heading"><div><p class="eyebrow">THE RESULTS</p><h2>好一场，精彩的冒险。</h2><p>${T.MODES[room.mode].rule}。</p></div></div><table class="results-table"><caption class="sr-only">本车结算名次与积分</caption><thead><tr><th scope="col">名次</th><th scope="col">指挥官</th>${room.mode === "overlay" ? '<th scope="col">个人分</th><th scope="col">组别</th>' : ""}<th scope="col">积分</th></tr></thead><tbody>${entries.map(player => `<tr><td>${String(player.rank).padStart(2, "0")}</td><td>${E(T.shortName(player.battletag))} <span class="tag-suffix">#${E(player.battletag.split("#").pop())}</span></td>${room.mode === "overlay" ? `<td>${player.base}</td><td>${player.pair}</td>` : ""}<td>${player.points}</td></tr>`).join("")}</tbody></table><p class="copy-note">本车已存入历史房间。这里只保存对局结果；发入群并由机器人处理后，才会进入群积分榜。</p><a class="button" href="#/history">查看历史房间 ↗</a></section><section class="panel"><div class="panel-heading"><div><p class="eyebrow">COPY, CHECK, AND SHARE</p><h2>把这一局，留在群里。</h2><p>已生成机器人兼容的完整报分模板。</p></div></div><label class="sr-only" for="result-text">可复制报分消息</label><textarea id="result-text" class="result-text" readonly spellcheck="false">${E(room.result_text)}</textarea><p class="copy-note">复制到 <b>${E(room.group)} 群</b>。粘贴后请在微信里重新选择 @ 萌友小鹿机器人：纯文本“@”不一定形成真正艾特。请勿重复报分；此版本尚未直接提交给机器人。</p><button class="button primary full" data-action="copy-result">复制积分消息 <span aria-hidden="true">↗</span></button></section></div></div>`;
  }
  function render() {
    const current = route();
    document.body.classList.toggle("battle-view", current.page === "car");
    if (sceneCleanup) { sceneCleanup(); sceneCleanup = null; }
    document.querySelectorAll("[data-nav]").forEach(el => el.classList.toggle("active", el.dataset.nav === (current.section ? "resources" : current.page === "car" ? state.room?.status === "finished" ? "history" : "hall" : current.page)));
    if (current.page === "home") { app.innerHTML = homeMarkup(); sceneCleanup = setupScene(); }
    else if (current.page === "hall" || current.page === "history") app.innerHTML = hallMarkup(current.page === "history");
    else if (current.page === "demo") { const demo = ensureDemoRoom(); app.innerHTML = demo.status === "finished" ? `${demoSettledMarkup(demo)}${demoCopyMarkup(demo)}` : `${demoMarkup(demo)}${demo.status === "waiting" ? demoModeMarkup(demo) : ""}`; }
    else if (state.room) app.innerHTML = state.room.status === "finished" ? settledMarkup(state.room) : playingMarkup(state.room);
    else app.innerHTML = '<section class="loading-view"><p class="eyebrow">THE TAVERN</p><h1>正在找到你的牌桌。</h1><p>请稍等片刻。</p></section>';
    app.querySelectorAll('[data-action]:not([data-action="copy-result"]):not([data-action="share-room"]):not([data-action="enter-tavern"]):not([data-action="view-community"])').forEach(el => { if (state.busy) el.disabled = true; });
    updateIdentity();
  }
  async function refresh(force = false, initial = false) {
    const current = route(), epoch = state.epoch;
    try {
      if (current.page === "demo") { ensureDemoRoom(); render(); return; }
      const data = current.page === "car" ? await api(`/api/rooms/${encodeURIComponent(current.id || "")}`) : current.page === "home" ? null : await api(`/api/rooms?history=${current.page === "history" ? 1 : 0}&group=${state.group}`);
      if (epoch !== state.epoch) return;
      if (data?.room) state.room = data.room;
      if (data?.rooms) state.rooms = data.rooms;
      const signature = JSON.stringify([current.page, current.id, data, state.profile, state.filter, state.group, state.busy]);
      if (force || signature !== state.signature) { state.signature = signature; render(); }
      if (initial && current.section) requestAnimationFrame(() => document.getElementById(current.section)?.scrollIntoView());
    } catch (error) {
      if (epoch !== state.epoch) return;
      if (error.status === 404 && current.page === "car") { state.room = null; location.hash = "#/hall"; toast(error.message, true); }
      else if (initial) { render(); toast(error.message, true); }
    }
  }
  function modalTop(eyebrow, title) { return `<div class="modal-top"><div><p class="eyebrow">${eyebrow}</p><h2 id="modal-title">${title}</h2></div><button class="icon-button" type="button" data-action="close-modal" aria-label="关闭">×</button></div>`; }
  function openModal(markup) { modal.innerHTML = markup; if (!modal.open) modal.showModal(); }
  function identity(callback = null) {
    identityCallback = callback;
    if (state.profile) {
      openModal(`${modalTop("YOUR IDENTITY", "炉边的你。")}<p class="identity-tag">${E(state.profile.battletag)}</p><p class="modal-intro">这个身份记在当前浏览器里。战网 ID 是自填身份，尚未验证账号归属；队长权限绑定此浏览器会话，不会仅凭同名转移。</p><p class="modal-intro">有未结束的车时，先退车或完成比赛，才能切换身份。清除 Cookie 会失去本车队长权限。</p><p id="form-error" class="form-error" role="alert" hidden></p><div class="modal-footer"><button class="button" data-action="logout">切换身份</button><button class="button primary" data-action="close-modal">继续打牌</button></div>`);
      return;
    }
    openModal(`${modalTop("TAKE YOUR SEAT", "先登记战网 ID")}<p class="modal-intro">需要先登录本网站，才能上车、登记出局或撤回出局。</p><form id="identity-form"><label class="field"><span class="field-label">你的战网 ID</span><input name="battletag" placeholder="例如：炉边旅人#12345" maxlength="64" autocomplete="off" autocapitalize="off" required><small>格式为 名字#数字。全角 ＃ 也可以；请勿使用群昵称简写。</small></label><p id="form-error" class="form-error" role="alert" hidden></p><button class="button primary full" type="submit">记住身份，继续 →</button></form><p class="muted-note">身份仅用于本网站房间，不登录你的战网或微信账号。</p>`);
  }
  function shanghaiIsSunday() {
    return new Intl.DateTimeFormat("en-US", { timeZone: "Asia/Shanghai", weekday: "short" }).format(new Date()) === "Sun";
  }
  function createModeForGroup(group) {
    return group === "3" ? "doubles" : shanghaiIsSunday() ? "overlay" : "solo";
  }
  function createModal() {
    if (!state.profile) return identity(createModal);
    const weekday = shanghaiIsSunday(), mode = createModeForGroup(CREATE_GROUPS[0]);
    const modeOptions = `<option value="${mode}" selected disabled>${T.MODES[mode].name}（按日期自动）</option><option value="doubles">双打内战</option>`;
    openModal(`${modalTop("YOU ARE THE CAPTAIN", "准备开一桌？")}<p class="modal-intro">你将作为队长，带这辆车从集结走到完赛。</p><form id="create-form"><label class="field"><span class="field-label">这一车的附言 / 名称</span><input name="title" value="${E(state.profile.battletag)}" maxlength="80" required><small>默认使用队长战网 ID；你也可以改成“晚饭后第一局”等附言。报分会自动带上车号。</small></label><div class="field-row"><label class="field"><span class="field-label">发到哪个群</span><select name="group">${CREATE_GROUPS.map(group => `<option value="${group}">${group} 群</option>`).join("")}</select></label><label class="field"><span class="field-label">本局模式</span><select name="mode">${modeOptions}</select></label></div><p id="mode-help" class="modal-intro">${T.MODES[mode].rule}。${weekday ? "今天是周日，单打自动使用叠加规则；不能手动改为普通单打。" : "今天按普通单打规则；选择双打后会自动切换到 3 群。"}</p><p id="form-error" class="form-error" role="alert" hidden></p><button class="button primary full" type="submit">创建并入座 →</button></form>`);
  }
  function syncCreateGroups(form, doubles = form.elements.mode.value === "doubles") {
    const select = form.elements.group;
    const groups = doubles ? ["3"] : CREATE_GROUPS;
    const selected = groups.includes(select.value) ? select.value : groups[0];
    select.innerHTML = groups.map(group => `<option value="${group}">${group} 群${doubles ? "（双打固定）" : ""}</option>`).join("");
    select.value = selected;
    const mode = createModeForGroup(selected), modeSelect = form.elements.mode;
    modeSelect.innerHTML = doubles ? `<option value="doubles">双打内战</option><option value="auto">按日期自动单打</option>` : `<option value="${mode}" selected disabled>${T.MODES[mode].name}（按日期自动）</option><option value="doubles">双打内战</option>`;
    modeSelect.value = mode;
    document.getElementById("mode-help").textContent = mode === "doubles"
      ? "3 群自动使用双打规则；周日双打不叠加。"
      : shanghaiIsSunday() ? "今天是周日，单打自动使用叠加规则；不能手动改为普通单打。"
        : "今天按普通单打规则；满 8 人后，队长开始本局。";
  }
  async function mutate(type, extra = {}) {
    if (state.busy || !state.room) return;
    if (!state.profile) return identity(() => mutate(type, extra));
    const actionRoom = state.room, epoch = state.epoch;
    state.busy = true; render();
    try {
      const data = await api(`/api/rooms/${actionRoom.id}/actions`, { type, revision: actionRoom.revision, ...extra }, "POST");
      if (epoch !== state.epoch) { await refresh(true); return; }
      if (!data.room) { modal.close(); location.hash = "#/hall"; toast("这辆车已取消。下次炉边见。"); }
      else { state.room = data.room; state.signature = ""; render(); toast(({ join: "上车成功，欢迎入座。", leave: "已退车，座位留给下一位朋友。", start: "开战！从最后一名开始登记出局。", eliminate: "出局顺序已登记。", undo: "已撤销最后一次出局登记。", shuffle: "新搭子已经分好，开始前请核对。", finish: "本车已存入历史。别忘了把积分消息发到原群。", request_swap: "换座请求已发出，等对方同意。", respond_swap: "换座请求已处理。", cancel_swap: "已撤回换座请求。", kick: "已移出队员，座位已释放。" })[type] || "已更新。"); }
    } catch (error) {
      toast(error.message, true);
      if (error.status === 401) { state.profile = null; updateIdentity(); }
      await refresh(true);
    } finally { state.busy = false; render(); }
  }
  async function copy(text, success, fallbackElement) {
    try { await navigator.clipboard.writeText(text); toast(success); }
    catch {
      const textarea = fallbackElement || document.createElement("textarea");
      if (!fallbackElement) { textarea.value = text; textarea.style.position = "fixed"; textarea.style.left = "-9999px"; document.body.append(textarea); }
      textarea.focus(); textarea.select();
      let copied = false; try { copied = document.execCommand("copy"); } catch { /* Manual selection remains available. */ }
      if (!fallbackElement) textarea.remove();
      toast(copied ? success : fallbackElement ? "已选中报分消息，请按 Ctrl+C 或长按复制。" : "未能自动复制，请从浏览器地址栏复制房间链接。", !copied);
    }
  }
  function setupScene() {
    const hero = document.getElementById("tavern-entry"), welcome = hero.querySelector(".hero-welcome"), inside = hero.querySelector(".hero-inside");
    const reduced = matchMedia("(prefers-reduced-motion: reduce)"), fine = matchMedia("(pointer: fine)");
    let raf = 0, mouseX = 0, mouseY = 0;
    function update() {
      raf = 0;
      const rect = hero.getBoundingClientRect(), navHeight = document.querySelector(".topbar").getBoundingClientRect().height;
      document.documentElement.style.setProperty("--nav-height", `${navHeight}px`);
      document.documentElement.style.setProperty("--hero-bottom-height", `${hero.querySelector(".hero-bottom").getBoundingClientRect().height}px`);
      const length = Math.max(1, hero.offsetHeight - (innerHeight - navHeight));
      const progress = Math.max(0, Math.min(1, (navHeight - rect.top) / length));
      hero.style.setProperty("--entry", progress.toFixed(4));
      hero.style.setProperty("--mouse-x", reduced.matches || !fine.matches ? "0px" : `${mouseX * 10}px`);
      hero.style.setProperty("--mouse-y", reduced.matches || !fine.matches ? "0px" : `${mouseY * 7}px`);
      const entered = progress > .44;
      welcome.inert = entered; welcome.setAttribute("aria-hidden", String(entered));
      inside.inert = !entered; inside.setAttribute("aria-hidden", String(!entered));
      document.getElementById("entry-caption").textContent = progress > .85 ? "继续向下 · 认识萌友小酒馆" : "向下滚动 · 推开酒馆大门";
    }
    function request() { if (!raf) raf = requestAnimationFrame(update); }
    function move(event) { if (!fine.matches || reduced.matches) return; const rect = hero.getBoundingClientRect(); mouseX = (event.clientX / innerWidth - .5) * 2; mouseY = ((event.clientY - rect.top) / Math.min(rect.height, innerHeight) - .5) * 2; request(); }
    function leave() { mouseX = 0; mouseY = 0; request(); }
    addEventListener("scroll", request, { passive: true }); addEventListener("resize", request); hero.addEventListener("pointermove", move, { passive: true }); hero.addEventListener("pointerleave", leave); reduced.addEventListener("change", request); request();
    return () => { removeEventListener("scroll", request); removeEventListener("resize", request); hero.removeEventListener("pointermove", move); hero.removeEventListener("pointerleave", leave); reduced.removeEventListener("change", request); cancelAnimationFrame(raf); };
  }
  document.addEventListener("click", async event => {
    const button = event.target.closest("[data-action]");
    if (!button || button.disabled) return;
    const action = button.dataset.action;
    if (action === "card-noop") return;
    if (action === "close-modal") { modal.close(); identityCallback = null; }
    else if (action === "create") createModal();
    else if (action === "refresh") await refresh(true);
    else if (action === "enter-tavern") { const hero = document.getElementById("tavern-entry"), nav = document.querySelector(".topbar").offsetHeight; const progress = Number(hero.style.getPropertyValue("--entry")); if (progress > .85) document.getElementById("community").scrollIntoView(); else scrollTo({ top: hero.offsetTop + (hero.offsetHeight - innerHeight + nav) * .88 - nav, behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "instant" : "smooth" }); }
    else if (action === "view-community") document.getElementById("community").scrollIntoView();
    else if (action === "copy-result") await copy(state.room.result_text, "积分消息已复制。请发到原群，并在微信中真正 @ 小鹿。", document.getElementById("result-text"));
    else if (action === "copy-player") await copy(button.dataset.player, `已复制完整战网 ID：${button.dataset.player}`);
    else if (action.startsWith("demo-")) await demoAction(action, button.dataset.target);
    else if (action === "share-room") {
      const link = new URL(location.origin + location.pathname);
      link.searchParams.set("r", state.room.code);
      await copy(link.toString(), "短房间链接已复制。发给本车的伙伴吧。");
    }
    else if (action === "confirm-cancel") openModal(`${modalTop("CANCEL THIS TABLE", "确定取消这辆车？")}<p class="modal-intro">只会取消本车，不影响其他房间。已上车的伙伴会看到房间已取消；请同时在群里告知大家。</p><div class="modal-footer"><button class="button" data-action="close-modal">继续等人</button><button class="button danger" data-action="cancel">确认取消</button></div>`);
    else if (action === "request-swap") {
      const targetPlayer = state.room?.players.find(player => player.id === button.dataset.target);
      if (targetPlayer) openModal(`${modalTop("SEAT REQUEST", "申请交换座位？")}<p class="modal-intro">向 <b>${E(targetPlayer.battletag)}</b> 发起请求。只有对方明确同意后，两个座位才会交换。</p><div class="modal-footer"><button class="button" data-action="close-modal">先不换</button><button class="button primary" data-action="request-swap-confirm" data-target="${E(targetPlayer.id)}">发出请求</button></div>`);
    }
    else if (action === "request-swap-confirm") { modal.close(); await mutate("request_swap", { target: button.dataset.target }); }
    else if (action === "respond-swap") await mutate("respond_swap", { target: button.dataset.target, request_id: button.dataset.requestId });
    else if (action === "cancel-swap") await mutate("cancel_swap", { request_id: button.dataset.requestId });
    else if (action === "kick-player") {
      const targetPlayer = state.room?.players.find(player => player.id === button.dataset.target);
      if (targetPlayer) openModal(`${modalTop("REMOVE PLAYER", "移出这位队员？")}<p class="modal-intro">将 <b>${E(targetPlayer.battletag)}</b> 移出等待中的车次，释放座位。对方之后仍可重新申请上车。</p><div class="modal-footer"><button class="button" data-action="close-modal">暂不移出</button><button class="button danger" data-action="kick-player-confirm" data-target="${E(targetPlayer.id)}">确认移出</button></div>`);
    }
    else if (action === "kick-player-confirm") { modal.close(); await mutate("kick", { target: button.dataset.target }); }
    else if (action === "logout") {
      try { await api("/api/session", undefined, "DELETE"); state.profile = null; updateIdentity(); identity(); await refresh(true); }
      catch (error) { const el = document.getElementById("form-error"); el.textContent = error.message; el.hidden = false; }
    }
    else if (["join", "leave", "start", "eliminate", "undo", "finish", "shuffle", "cancel"].includes(action)) await mutate(action, ["eliminate", "undo"].includes(action) ? { target: button.dataset.target } : {});
  });
  document.addEventListener("click", event => { const filter = event.target.closest("[data-filter]"); if (filter && !event.target.closest("[data-action]")) { state.filter = filter.dataset.filter; render(); } });
  document.addEventListener("change", async event => {
    if (event.target.id === "group-filter") { state.group = event.target.value; state.epoch++; await refresh(true); }
    if (event.target.matches("[data-demo-mode]")) demoAction("demo-mode", event.target.value);
    const form = event.target.closest("#create-form");
    if (form && ["group", "mode"].includes(event.target.name)) {
      if (event.target.name === "group") form.elements.mode.value = form.elements.group.value === "3" ? "doubles" : form.elements.mode.value === "doubles" ? "solo" : form.elements.mode.value;
      else syncCreateGroups(form, form.elements.mode.value === "doubles");
      document.getElementById("mode-help").textContent = T.MODES[form.elements.mode.value].rule + (form.elements.mode.value === "doubles" ? "。周日双打不叠加。" : "。");
    }
  });
  document.addEventListener("submit", async event => {
    if (!["identity-form", "create-form"].includes(event.target.id)) return;
    event.preventDefault(); const form = event.target, submit = form.querySelector('[type="submit"]'), errorEl = document.getElementById("form-error");
    if (submit.disabled) return;
    submit.disabled = true; errorEl.hidden = true;
    try {
      const data = Object.fromEntries(new FormData(form));
      if (form.id === "identity-form") { const result = await api("/api/session", data, "POST"); state.profile = result.profile; updateIdentity(); modal.close(); const callback = identityCallback; identityCallback = null; render(); if (callback) callback(); }
      else { data.mode = createModeForGroup(data.group); const result = await api("/api/rooms", data, "POST"); modal.close(); state.room = result.room; location.hash = `#/car/${result.room.id}`; toast("发车成功。你是这辆车的队长。"); }
    } catch (error) { errorEl.textContent = error.message; errorEl.hidden = false; }
    finally { submit.disabled = false; }
  });
  document.getElementById("identity-button").addEventListener("click", () => identity());
  document.getElementById("theme-toggle").addEventListener("click", () => {
    const theme = document.documentElement.dataset.theme === "dark" ? "light" : "dark"; setTheme(theme);
    try { localStorage.setItem("mengyou-theme", theme); } catch { /* Appearance preference is optional. */ }
  });
  function setTheme(theme) { document.documentElement.dataset.theme = theme; const el = document.getElementById("theme-toggle"); el.textContent = theme === "dark" ? "☼" : "☾"; el.setAttribute("aria-label", theme === "dark" ? "切换浅色模式" : "切换深色模式"); }
  try { setTheme(localStorage.getItem("mengyou-theme") === "light" ? "light" : "dark"); } catch { setTheme("dark"); }
  addEventListener("hashchange", async () => { state.epoch++; state.signature = ""; if (route().page === "car") state.room = null; render(); scrollTo(0, 0); await refresh(true, true); });
  modal.addEventListener("click", event => { if (event.target === modal) { const rect = modal.getBoundingClientRect(); if (event.clientX < rect.left || event.clientX > rect.right || event.clientY < rect.top || event.clientY > rect.bottom) modal.close(); } });
  modal.addEventListener("close", () => { if (!modal.open) identityCallback = null; });
  let polling = false;
  setInterval(async () => { if (document.hidden || state.busy || polling || ["home", "demo"].includes(route().page)) return; polling = true; try { await refresh(); } finally { polling = false; } }, 2000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(true); });
  async function boot() { render(); try { state.profile = (await api("/api/session")).profile; } catch (error) { toast(error.message, true); } updateIdentity(); await refresh(true, true); }
  boot();
})();
