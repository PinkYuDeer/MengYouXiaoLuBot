import fs from "node:fs/promises";
import path from "node:path";
import { SpreadsheetFile, Workbook } from "@oai/artifact-tool";

const [analysisPath, outputPath, previewDir] = process.argv.slice(2);
if (!analysisPath || !outputPath || !previewDir) {
  throw new Error("Usage: node build_points_workbook.mjs analysis.json output.xlsx preview-dir");
}

const result = JSON.parse(await fs.readFile(analysisPath, "utf8"));
const ANALYSIS_SCHEMA_VERSION = 2;

function contractError(location, expected, value) {
  const actual = value === null ? "null" : Array.isArray(value) ? "array" : typeof value;
  throw new Error(`Invalid analysis JSON at ${location}: expected ${expected}, got ${actual}.`);
}

function requireObject(value, location) {
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    contractError(location, "object", value);
  }
  return value;
}

function requireArray(value, location) {
  if (!Array.isArray(value)) contractError(location, "array", value);
  return value;
}

function requireType(value, type, location) {
  if (typeof value !== type) contractError(location, type, value);
  return value;
}

function requireFields(row, location, fields) {
  requireObject(row, location);
  for (const [field, type] of Object.entries(fields)) {
    if (!(field in row)) contractError(`${location}.${field}`, type, undefined);
    if (type === "array") requireArray(row[field], `${location}.${field}`);
    else if (type === "object") requireObject(row[field], `${location}.${field}`);
    else if (type.includes("|null") && row[field] === null) continue;
    else requireType(row[field], type.replace("|null", ""), `${location}.${field}`);
  }
}

function requireRows(rows, location, fields) {
  requireArray(rows, location).forEach((row, index) => {
    requireFields(row, `${location}[${index}]`, fields);
  });
}

function requireMessage(message, location) {
  if (message === null) return;
  requireFields(message, location, {
    message_key: "string",
    sender_room_nickname: "string",
    content: "string",
    created_at: "number",
  });
}

function requireMatrix(matrix, location, expectedTail) {
  requireFields(matrix, location, { columns: "array", rows: "array" });
  if (matrix.columns.length < 3 || matrix.columns.some((column) => typeof column !== "string")) {
    contractError(`${location}.columns`, "at least 3 string columns", matrix.columns);
  }
  if (new Set(matrix.columns).size !== matrix.columns.length) {
    throw new Error(`Invalid analysis JSON at ${location}.columns: column names must be unique.`);
  }
  const actualTail = matrix.columns.slice(-expectedTail.length);
  if (matrix.columns[0] !== "群昵称" || actualTail.join("\u0000") !== expectedTail.join("\u0000")) {
    throw new Error(
      `Invalid analysis JSON at ${location}.columns: expected leading 群昵称 and trailing ${expectedTail.join(", ")}; got ${matrix.columns.join(", ")}.`,
    );
  }
  matrix.rows.forEach((row, index) => {
    requireObject(row, `${location}.rows[${index}]`);
    requireType(row.member_username, "string", `${location}.rows[${index}].member_username`);
    for (const column of matrix.columns) {
      if (!(column in row)) contractError(`${location}.rows[${index}].${column}`, "present", undefined);
      const value = row[column];
      if (column === "群昵称") requireType(value, "string", `${location}.rows[${index}].${column}`);
      else if (value !== null) requireType(value, "number", `${location}.rows[${index}].${column}`);
    }
    for (const column of expectedTail) {
      requireType(row[column], "number", `${location}.rows[${index}].${column}`);
    }
  });
}

function assertAnalysisContract(payload) {
  requireObject(payload, "result");
  if (payload.analysis_schema_version !== ANALYSIS_SCHEMA_VERSION) {
    throw new Error(
      `Unsupported analysis JSON schema: expected ${ANALYSIS_SCHEMA_VERSION}, got ${String(payload.analysis_schema_version)}.`,
    );
  }
  const scalarTypes = {
    room_username: "string",
    room_short_name: "string",
    room_display_name: "string",
    timezone: "string",
    start: "string",
    end: "string",
    period_scope: "string",
    trust_context: "boolean",
    all_message_count: "number",
    car_count: "number",
    valid_message_count: "number",
    pending_message_count: "number",
    counted_member_count: "number",
    total_points: "number",
  };
  for (const [field, type] of Object.entries(scalarTypes)) {
    if (!(field in payload)) contractError(`result.${field}`, type, undefined);
    requireType(payload[field], type, `result.${field}`);
  }
  if (!["all", "selected"].includes(payload.period_scope)) {
    throw new Error(`Invalid analysis JSON at result.period_scope: ${payload.period_scope}.`);
  }

  requireRows(payload.all_messages, "result.all_messages", {
    message_key: "string",
    sender_username: "string",
    sender_room_nickname: "string",
    sent_at: "string",
    local_type: "number",
    is_valid: "boolean",
    invalid_reason: "string",
    analysis_status: "string",
    content: "string",
  });
  requireRows(payload.car_table, "result.car_table", {
    car_number: "string",
    sent_at: "string",
    scoring_status: "string",
    pending_ids: "array",
    captain_id: "string",
    captain_battle_id: "string",
    relay_duration_seconds: "number|null",
    relay_messages: "array",
    score_messages: "array",
  });
  payload.car_table.forEach((row, index) => {
    if (!row.pending_ids.every((value) => typeof value === "string" && value.length > 0)) {
      throw new Error(`Invalid analysis JSON at result.car_table[${index}].pending_ids: expected non-empty strings.`);
    }
    const holdReason = row.scoring_hold_reason ?? "";
    if (typeof holdReason !== "string") {
      throw new Error("Invalid analysis JSON: scoring_hold_reason must be a string.");
    }
    const expectedPendingStatus = `待确认：${holdReason || row.pending_ids.join("、")}`;
    const validStatuses = row.pending_ids.length
      ? new Set([expectedPendingStatus])
      : new Set(["已记分", "已记分（X名次作废）"]);
    if (!validStatuses.has(row.scoring_status)) {
      throw new Error(`Invalid analysis JSON at result.car_table[${index}].scoring_status: ${row.scoring_status}.`);
    }
    requireMessage(row.final_message, `result.car_table[${index}].final_message`);
    row.relay_messages.forEach((message, messageIndex) => requireMessage(
      message,
      `result.car_table[${index}].relay_messages[${messageIndex}]`,
    ));
    row.score_messages.forEach((message, messageIndex) => requireMessage(
      message,
      `result.car_table[${index}].score_messages[${messageIndex}]`,
    ));
  });
  requireMatrix(payload.rank_table, "result.rank_table", ["局数", "平均名次"]);
  requireMatrix(payload.points_table, "result.points_table", ["局数", "合计"]);
  const rankGameColumns = payload.rank_table.columns.slice(1, -2);
  const pointsGameColumns = payload.points_table.columns.slice(1, -2);
  if (rankGameColumns.join("\u0000") !== pointsGameColumns.join("\u0000")) {
    throw new Error("Invalid analysis JSON: rank and points game columns are not aligned.");
  }
  const carColumns = payload.car_table.map((row) => row.car_number);
  if (rankGameColumns.join("\u0000") !== carColumns.join("\u0000")) {
    throw new Error("Invalid analysis JSON: rank/points game columns do not match car_table.");
  }
  if (payload.all_message_count !== payload.all_messages.length) {
    throw new Error("Invalid analysis JSON: all_message_count does not match all_messages length.");
  }
  if (payload.car_count !== payload.car_table.length) {
    throw new Error("Invalid analysis JSON: car_count does not match car_table length.");
  }
  if (payload.counted_member_count !== payload.points_table.rows.length) {
    throw new Error("Invalid analysis JSON: counted_member_count does not match points_table rows.");
  }
  const calculatedTotal = payload.points_table.rows.reduce((sum, row) => sum + row["合计"], 0);
  if (payload.total_points !== calculatedTotal) {
    throw new Error("Invalid analysis JSON: total_points does not match points_table totals.");
  }

  requireRows(payload.pending_matches, "result.pending_matches", {
    car_number: "string", message_key: "string", sender_room_nickname: "string",
    sent_at: "string", template_type: "string", input_id: "string",
    base_suggestion: "string", suggested_room_nickname: "string",
    suggested_member_username: "string", match_method: "string", match_methods: "string",
    match_rule_details: "string", confidence: "number", confidence_level: "string",
    context_evidence: "string", candidates: "string", rank: "number",
    points_if_confirmed: "number", confirmation_status: "string",
  });
  requireRows(payload.auto_confirmed_matches, "result.auto_confirmed_matches", {
    car_number: "string", message_key: "string", sender_room_nickname: "string",
    sent_at: "string", template_type: "string", input_id: "string",
    suggested_room_nickname: "string", suggested_member_username: "string",
    match_method: "string", match_methods: "string", match_rule_details: "string",
    confidence: "number", confidence_level: "string", base_suggestion: "string",
    context_evidence: "string", rank: "number", points: "number",
    confirmation_status: "string",
  });
  requireRows(payload.used_aliases, "result.used_aliases", {
    template_id: "string", room_nickname_id: "string", battle_id: "string",
  });
  requireRows(payload.room_table, "result.room_table", {
    display_name: "string", short_name: "string", room_username: "string", is_current: "boolean",
  });
}

assertAnalysisContract(result);
console.error(`[Workbook] Loaded analysis: ${result.all_message_count ?? 0} messages, ${result.car_count ?? 0} cars.`);
const workbook = Workbook.create();

const COLORS = {
  navy: "#123047",
  teal: "#0F766E",
  tealLight: "#CCFBF1",
  blueLight: "#DBEAFE",
  text: "#17202A",
  muted: "#5F6B76",
  line: "#D8E1E8",
  white: "#FFFFFF",
  green: "#DCFCE7",
  greenText: "#166534",
  yellow: "#FEF3C7",
  yellowText: "#92400E",
  orange: "#FFEDD5",
  orangeText: "#9A3412",
  red: "#FEE2E2",
  redText: "#991B1B",
  gray: "#F3F4F6",
};
const DUPLICATE_GAME_PALETTE = [
  "#E0E7FF", "#FCE7F3", "#EDE9FE", "#CFFAFE",
  "#FEF3C7", "#DCFCE7", "#FFEDD5", "#DBEAFE",
];

function duplicateGameColorMap(pointsMatrix) {
  const gameColumns = pointsMatrix.columns.slice(1, -2);
  const signatures = new Map();
  gameColumns.forEach((column) => {
    const signature = pointsMatrix.rows
      .filter((row) => row[column] !== null && row[column] !== undefined)
      .map((row) => [String(row["群昵称"]), row[column]])
      .sort((left, right) => left[0].localeCompare(right[0], "zh-CN"));
    if (!signature.length) return;
    const key = JSON.stringify(signature);
    if (!signatures.has(key)) signatures.set(key, []);
    signatures.get(key).push(column);
  });
  const colors = new Map();
  [...signatures.values()]
    .filter((columns) => columns.length > 1)
    .sort((left, right) => gameColumns.indexOf(left[0]) - gameColumns.indexOf(right[0]))
    .forEach((columns, index) => {
      const color = DUPLICATE_GAME_PALETTE[index % DUPLICATE_GAME_PALETTE.length];
      columns.forEach((column) => colors.set(column, color));
    });
  return colors;
}

const duplicateGameColors = duplicateGameColorMap(result.points_table);

const tableRanges = new Map();
const overview = workbook.worksheets.add("概览");

function columnName(index) {
  let value = index + 1;
  let name = "";
  while (value > 0) {
    value -= 1;
    name = String.fromCharCode(65 + (value % 26)) + name;
    value = Math.floor(value / 26);
  }
  return name;
}

function asDate(value) {
  return value ? new Date(value.replace(" ", "T") + "Z") : null;
}

function asTextId(value) {
  return value ? `msg-${String(value)}` : "";
}

function formatMessage(message) {
  if (!message) return "";
  return [
    asTextId(message.message_key),
    message.sender_room_nickname,
    message.content,
  ].join("\n");
}

function styleBase(sheet) {
  sheet.showGridLines = false;
  sheet.freezePanes.freezeRows(4);
}

function addTitle(sheet, title, subtitle, columnCount) {
  const lastColumn = columnName(Math.max(0, columnCount - 1));
  sheet.getRange(`A1:${lastColumn}1`).merge();
  sheet.getRange("A1").values = [[title]];
  sheet.getRange(`A1:${lastColumn}1`).format = {
    fill: COLORS.navy,
    font: { bold: true, color: COLORS.white, size: 16 },
    verticalAlignment: "center",
  };
  sheet.getRange("A1").format.rowHeight = 32;
  sheet.getRange(`A2:${lastColumn}2`).merge();
  sheet.getRange("A2").values = [[subtitle]];
  sheet.getRange(`A2:${lastColumn}2`).format = {
    fill: COLORS.blueLight,
    font: { color: COLORS.muted, size: 10 },
    wrapText: true,
    verticalAlignment: "center",
  };
  sheet.getRange("A2").format.rowHeight = 30;
}

function writeTabularSheet({ name, title, subtitle, headers, rows, widths, tableName, textColumns = [] }) {
  const sheet = workbook.worksheets.add(name);
  styleBase(sheet);
  addTitle(sheet, title, subtitle, headers.length);
  const lastColumn = columnName(headers.length - 1);
  sheet.getRange(`A4:${lastColumn}4`).values = [headers];
  sheet.getRange(`A4:${lastColumn}4`).format = {
    fill: COLORS.teal,
    font: { bold: true, color: COLORS.white },
    horizontalAlignment: "center",
    verticalAlignment: "center",
    wrapText: true,
    borders: { preset: "outside", style: "thin", color: COLORS.teal },
  };
  sheet.getRange("A4").format.rowHeight = 28;
  if (rows.length) {
    const lastRow = 4 + rows.length;
    const textColumnSet = new Set(textColumns);
    const valueRows = rows.map((row) => row.map((value, index) => (
      textColumnSet.has(index) && value !== null && value !== undefined && value !== "" ? null : value
    )));
    textColumns.forEach((index) => {
      sheet.getRange(`${columnName(index)}5:${columnName(index)}${lastRow}`).format.numberFormat = "@";
    });
    sheet.getRange(`A5:${lastColumn}${lastRow}`).values = valueRows;
    textColumns.forEach((index) => {
      sheet.getRange(`${columnName(index)}5:${columnName(index)}${lastRow}`).formulas = rows.map((row) => {
        const value = row[index];
        const escaped = String(value ?? "").replaceAll('"', '""');
        return [`="${escaped}"`];
      });
    });
    sheet.getRange(`A5:${lastColumn}${lastRow}`).format = {
      font: { color: COLORS.text, size: 10 },
      verticalAlignment: "top",
      borders: {
        insideHorizontal: { style: "thin", color: COLORS.line },
        bottom: { style: "thin", color: COLORS.line },
      },
    };
    const table = sheet.tables.add(`A4:${lastColumn}${lastRow}`, true, tableName);
    table.style = "TableStyleMedium2";
    tableRanges.set(name, { lastRow, lastColumn });
  } else {
    sheet.getRange("A5").values = [["暂无记录"]];
    sheet.getRange(`A5:${lastColumn}5`).format = {
      fill: COLORS.gray,
      font: { italic: true, color: COLORS.muted },
    };
    tableRanges.set(name, { lastRow: 4, lastColumn });
  }
  widths.forEach((width, index) => {
    sheet.getRange(`${columnName(index)}:${columnName(index)}`).format.columnWidth = width;
  });
  return sheet;
}

function buildMatrixSheet(name, matrix, isPoints) {
  const gameColumns = matrix.columns.slice(1, -2);
  const trailing = matrix.columns.slice(-2);
  const headers = ["战网ID/群昵称", "微信ID", ...gameColumns, ...trailing];
  const rows = matrix.rows.map((row) => [
    row["群昵称"],
    row.member_username,
    ...gameColumns.map((column) => row[column] ?? null),
    null,
    null,
  ]);
  const sheet = writeTabularSheet({
    name,
    title: name,
    subtitle: `${isPoints
      ? "周末同一行两人的原始分相加，作为两人的本局积分；工作日按名次直接换算。"
      : "周末模板中的 1–8 分换算为 8–1 名；每一列是一局有效记录。"}${
      duplicateGameColors.size ? " 积分完全相同（含玩家身份）的车次列使用同色标识。" : ""
    }`,
    headers,
    rows,
    widths: [30, 24, ...gameColumns.map(() => 16), 10, 12],
    tableName: isPoints ? "PointsTable" : "RanksTable",
  });
  if (rows.length) {
    const firstGameCol = 2;
    const lastGameCol = firstGameCol + gameColumns.length - 1;
    const countCol = 2 + gameColumns.length;
    const summaryCol = countCol + 1;
    const lastRow = 4 + rows.length;
    if (gameColumns.length) {
      const firstGameLetter = columnName(firstGameCol);
      const lastGameLetter = columnName(lastGameCol);
      for (let row = 5; row <= lastRow; row += 1) {
        sheet.getRange(`${columnName(countCol)}${row}`).formulas = [
          [`=COUNT(${firstGameLetter}${row}:${lastGameLetter}${row})`],
        ];
        sheet.getRange(`${columnName(summaryCol)}${row}`).formulas = [[
          isPoints
            ? `=SUM(${firstGameLetter}${row}:${lastGameLetter}${row})`
            : `=IFERROR(AVERAGE(${firstGameLetter}${row}:${lastGameLetter}${row}),"")`,
        ]];
      }
      sheet.getRange(`${firstGameLetter}5:${lastGameLetter}${lastRow}`).format.numberFormat = "0";
      sheet.getRange(`${columnName(countCol)}5:${columnName(countCol)}${lastRow}`).format.numberFormat = "0";
      sheet.getRange(`${columnName(summaryCol)}5:${columnName(summaryCol)}${lastRow}`).format.numberFormat =
        isPoints ? "0" : "0.00";
    }
  }
  const lastRow = Math.max(4, 4 + rows.length);
  gameColumns.forEach((gameColumn, index) => {
    const fill = duplicateGameColors.get(gameColumn);
    if (!fill) return;
    const letter = columnName(index + 2);
    sheet.getRange(`${letter}4:${letter}${lastRow}`).format.fill = fill;
    sheet.getRange(`${letter}4`).format.font = { bold: true, color: COLORS.text };
  });
  return sheet;
}

const allMessageRows = result.all_messages.map((row) => [
  asTextId(row.message_key),
  row.sender_username,
  row.sender_room_nickname,
  asDate(row.sent_at),
  row.local_type,
  row.is_valid ? "有效" : "无效",
  row.invalid_reason,
  row.analysis_status,
  row.content,
]);
const allMessagesSheet = writeTabularSheet({
  name: "全部消息",
  title: "全部群消息",
  subtitle: "统计时段内采集到的全部群消息。分析状态用于区分积分终稿、待确认、过程模板、接龙、撤回和普通消息。",
  headers: ["消息ID", "发送者wxid", "发送者群昵称", "发送时间", "消息类型", "当前有效", "无效原因", "分析状态", "消息内容"],
  rows: allMessageRows,
  widths: [24, 25, 30, 20, 12, 12, 18, 24, 90],
  tableName: "AllMessagesTable",
  textColumns: [0],
});
if (allMessageRows.length) {
  const lastRow = 4 + allMessageRows.length;
  allMessagesSheet.getRange(`D5:D${lastRow}`).format.numberFormat = "yyyy-mm-dd hh:mm:ss";
  allMessagesSheet.getRange(`E5:E${lastRow}`).format.numberFormat = "0";
  allMessagesSheet.getRange(`I5:I${lastRow}`).format.wrapText = true;
  allMessagesSheet.freezePanes.freezeColumns(3);
}

const maxRelayMessages = Math.max(0, ...result.car_table.map((row) => row.relay_messages?.length ?? 0));
const maxScoreMessages = Math.max(0, ...result.car_table.map((row) => row.score_messages?.length ?? 0));
const relayHeaders = Array.from(
  { length: maxRelayMessages },
  (_, index) => `接龙消息${String(index + 1).padStart(2, "0")}`,
);
const scoreHeaders = Array.from(
  { length: maxScoreMessages },
  (_, index) => `登分消息${String(index + 1).padStart(2, "0")}`,
);
const carHeaders = [
  "车次ID", "日期", "时间", "积分状态", "队长ID", "队长战网ID", "接龙时长", "最终登记消息",
  ...relayHeaders, ...scoreHeaders,
];
const carRows = result.car_table.map((row) => [
  row.car_number,
  asDate(row.sent_at),
  asDate(row.sent_at),
  row.scoring_status,
  row.captain_id,
  row.captain_battle_id ?? "",
  row.relay_duration_seconds === null ? null : row.relay_duration_seconds / 86400,
  formatMessage(row.final_message),
  ...Array.from({ length: maxRelayMessages }, (_, index) => formatMessage(row.relay_messages?.[index])),
  ...Array.from({ length: maxScoreMessages }, (_, index) => formatMessage(row.score_messages?.[index])),
]);
const carLastColumn = columnName(carHeaders.length - 1);
const carSheet = writeTabularSheet({
  name: "车次表",
  title: "车次与相关消息（一车一行）",
  subtitle: "队长优先取登记中明确写出的队长，缺失时取接龙第1人，无接龙则待确认；待确认状态列出未确认ID，已确认玩家先登记。该车全部接龙和登分过程按发送时间展开。",
  headers: carHeaders,
  rows: carRows,
  widths: [24, 13, 11, 30, 24, 26, 12, 52, ...relayHeaders.map(() => 52), ...scoreHeaders.map(() => 52)],
  tableName: "CarMessagesTable",
});
if (carRows.length) {
  const lastRow = 4 + carRows.length;
  carSheet.getRange(`B5:B${lastRow}`).format.numberFormat = "yyyy-mm-dd";
  carSheet.getRange(`C5:C${lastRow}`).format.numberFormat = "hh:mm:ss";
  carSheet.getRange(`D5:D${lastRow}`).format.wrapText = true;
  carSheet.getRange(`G5:G${lastRow}`).format.numberFormat = "[h]:mm:ss";
  carSheet.getRange(`H5:${carLastColumn}${lastRow}`).format.wrapText = true;
  carSheet.getRange(`A5:${carLastColumn}${lastRow}`).format.rowHeight = 165;
  carSheet.freezePanes.freezeColumns(7);
  result.car_table.forEach((row, index) => {
    const targetRow = 5 + index;
    const isScored = row.scoring_status.startsWith("已记分");
    const fill = isScored ? COLORS.green : COLORS.yellow;
    const font = isScored ? COLORS.greenText : COLORS.yellowText;
    carSheet.getRange(`A${targetRow}:${carLastColumn}${targetRow}`).format = {
      fill,
      font: { color: font },
      borders: { bottom: { style: "thin", color: COLORS.line } },
    };
    carSheet.getRange(`A${targetRow}:G${targetRow}`).format.font = { color: font, bold: true };
    const duplicateFill = duplicateGameColors.get(row.car_number);
    if (duplicateFill) {
      carSheet.getRange(`A${targetRow}`).format = {
        fill: duplicateFill,
        font: { color: COLORS.text, bold: true },
      };
    }
  });
}

buildMatrixSheet("名次表", result.rank_table, false);
buildMatrixSheet("积分表", result.points_table, true);

const pendingRows = result.pending_matches.map((row) => [
  row.car_number,
  asTextId(row.message_key),
  row.sender_room_nickname,
  asDate(row.sent_at),
  row.template_type,
  row.input_id,
  row.base_suggestion,
  row.suggested_room_nickname,
  row.suggested_member_username,
  row.match_method,
  row.match_methods,
  row.match_rule_details,
  row.confidence,
  row.confidence_level,
  row.context_evidence,
  row.candidates,
  row.rank,
  row.points_if_confirmed,
  row.confirmation_status,
  "",
  row.suggested_room_nickname
    ? `uv run wechat-stats confirm ${result.room_username} "${row.input_id}" "${row.suggested_room_nickname}"`
    : "",
]);
const pendingSheet = writeTabularSheet({
  name: "待确认",
  title: "待确认匹配",
  subtitle: result.trust_context
    ? "Trust 模式已接受可归属到成员的中、高可信度上下文或模糊匹配；本表仅保留低可信度或未匹配项。红色未匹配项可信度为 0%。"
    : "严格模式下非精确/非别名匹配不会进入正式计分。复制最后一列命令完成确认；红色未匹配项可信度为 0%。",
  headers: [
    "车次号", "消息ID", "发送者群昵称", "发送时间", "模板", "模板ID", "基础匹配群昵称",
    "上下文建议群昵称", "建议wxid", "最终采用规则", "全部命中规则", "规则明细", "可信度", "可信等级",
    "上下文证据", "其他候选", "名次", "确认后积分", "状态", "人工确认群昵称", "确认命令",
  ],
  rows: pendingRows,
  widths: [12, 24, 28, 20, 20, 22, 32, 32, 24, 24, 38, 70, 10, 12, 65, 45, 9, 12, 12, 32, 75],
  tableName: "PendingMatchesTable",
  textColumns: [1],
});
if (pendingRows.length) {
  const lastRow = 4 + pendingRows.length;
  pendingSheet.getRange(`D5:D${lastRow}`).format.numberFormat = "yyyy-mm-dd hh:mm:ss";
  pendingSheet.getRange(`M5:M${lastRow}`).format.numberFormat = "0%";
  pendingSheet.getRange(`K5:U${lastRow}`).format.wrapText = true;
  pendingSheet.freezePanes.freezeColumns(6);
  result.pending_matches.forEach((row, index) => {
    const targetRow = 5 + index;
    let fill = COLORS.orange;
    let font = COLORS.orangeText;
    if (row.confidence_level === "高") {
      fill = COLORS.green;
      font = COLORS.greenText;
    } else if (row.confidence_level === "中") {
      fill = COLORS.yellow;
      font = COLORS.yellowText;
    } else if (row.confidence_level === "未匹配") {
      fill = COLORS.red;
      font = COLORS.redText;
    }
    pendingSheet.getRange(`A${targetRow}:U${targetRow}`).format = {
      fill,
      font: { color: font },
      borders: { bottom: { style: "thin", color: COLORS.line } },
    };
  });
}

if (result.trust_context) {
  const autoConfirmedRows = (result.auto_confirmed_matches ?? []).map((row) => [
    row.car_number,
    asTextId(row.message_key),
    row.sender_room_nickname,
    asDate(row.sent_at),
    row.template_type,
    row.input_id,
    row.suggested_room_nickname,
    row.suggested_member_username,
    row.match_method,
    row.match_methods,
    row.match_rule_details,
    row.confidence,
    row.confidence_level,
    row.base_suggestion,
    row.context_evidence,
    row.rank,
    row.points,
    row.confirmation_status,
    `uv run wechat-stats confirm ${result.room_username} "${row.input_id}" "${row.suggested_room_nickname}"`,
  ]);
  const autoConfirmedSheet = writeTabularSheet({
    name: "自动确认",
    title: "Trust 自动确认记录",
    subtitle: "仅列出 Trust 模式已计分、但尚未通过精确群昵称ID或别名表确认的匹配。全部命中规则及各自证据均保留。",
    headers: [
      "车次号", "消息ID", "发送者群昵称", "发送时间", "模板", "模板ID", "匹配战网ID/群昵称",
      "匹配wxid", "最终采用规则", "全部命中规则", "规则明细", "可信度", "可信等级",
      "基础匹配", "上下文证据", "名次", "积分", "状态", "转为人工别名命令",
    ],
    rows: autoConfirmedRows,
    widths: [12, 24, 28, 20, 20, 22, 34, 24, 24, 42, 75, 10, 12, 32, 65, 9, 10, 16, 80],
    tableName: "AutoConfirmedMatchesTable",
    textColumns: [1],
  });
  if (autoConfirmedRows.length) {
    const lastRow = 4 + autoConfirmedRows.length;
    autoConfirmedSheet.getRange(`D5:D${lastRow}`).format.numberFormat = "yyyy-mm-dd hh:mm:ss";
    autoConfirmedSheet.getRange(`L5:L${lastRow}`).format.numberFormat = "0%";
    autoConfirmedSheet.getRange(`J5:S${lastRow}`).format.wrapText = true;
    autoConfirmedSheet.freezePanes.freezeColumns(6);
    result.auto_confirmed_matches.forEach((row, index) => {
      const targetRow = 5 + index;
      const high = row.confidence_level === "高";
      autoConfirmedSheet.getRange(`A${targetRow}:S${targetRow}`).format = {
        fill: high ? COLORS.green : COLORS.yellow,
        font: { color: high ? COLORS.greenText : COLORS.yellowText },
        borders: { bottom: { style: "thin", color: COLORS.line } },
      };
    });
  }
}

const aliasRows = (result.used_aliases ?? []).map((row) => [
  row.template_id,
  row.room_nickname_id,
  row.battle_id,
]);
const aliasSheet = writeTabularSheet({
  name: "使用到的别名记录",
  title: "本次统计使用到的别名记录",
  subtitle: "仅展示本次有效计分中实际用于模板匹配或群昵称ID归并的别名；完整持久化配置仍位于 config/积分别名表.csv。",
  headers: ["模板中ID", "群昵称ID", "战网ID"],
  rows: aliasRows,
  widths: [32, 32, 40],
  tableName: "PlayerAliasesTable",
});
aliasSheet.freezePanes.freezeColumns(1);

overview.showGridLines = false;
overview.getRange("A1:H1").merge();
overview.getRange("A1").values = [[
  result.room_display_name
    ? `${result.room_display_name} 积分统计`
    : "炉石萌友小酒馆积分统计",
]];
overview.getRange("A1:H1").format = {
  fill: COLORS.navy,
  font: { bold: true, color: COLORS.white, size: 18 },
  verticalAlignment: "center",
};
overview.getRange("A1").format.rowHeight = 36;
overview.getRange("A2:H2").merge();
overview.getRange("A2").values = [[
  result.period_scope === "all"
    ? `统计区间：全部历史（${result.start} — ${result.end}，${result.timezone}）；匹配模式：${result.trust_context ? "Trust（接受中高可信度）" : "严格"}`
    : `统计区间：${result.start} — ${result.end}（${result.timezone}）；匹配模式：${result.trust_context ? "Trust（接受中高可信度）" : "严格"}`,
]];
overview.getRange("A2:H2").format = { fill: COLORS.blueLight, font: { color: COLORS.muted } };
overview.getRange("A4:B4").values = [["指标", "数量"]];
overview.getRange("A5:A9").values = [
  ["车次"],
  ["已记分车次"],
  ["待确认车次"],
  ["人数"],
  ["总积分"],
];
overview.getRange("B5:B9").formulas = [
  ["=IF('车次表'!$A$5=\"暂无记录\",0,COUNTA('车次表'!$A$5:$A$1004))"],
  ["=COUNTIF('车次表'!$D$5:$D$1004,\"已记分*\")"],
  ["=COUNTIF('车次表'!$D$5:$D$1004,\"待确认*\")"],
  ["=IF('积分表'!$A$5=\"暂无记录\",0,COUNTA('积分表'!$A$5:$A$1004))"],
  [result.points_table.rows.length
    ? `=SUM('积分表'!$${columnName(result.points_table.columns.length)}$5:$${columnName(result.points_table.columns.length)}$1004)`
    : "=0"],
];
overview.getRange("A4:B9").format.borders = { preset: "outside", style: "thin", color: COLORS.line };
overview.getRange("A4:B4").format = { fill: COLORS.teal, font: { bold: true, color: COLORS.white } };
overview.getRange("A5:A9").format = { fill: COLORS.tealLight, font: { bold: true, color: COLORS.text } };
overview.getRange("B5:B9").format = { font: { bold: true, color: COLORS.navy, size: 14 }, numberFormat: "0" };
overview.getRange("D4:H4").merge();
overview.getRange("D4").values = [["计分与质量控制规则"]];
overview.getRange("D4:H4").format = { fill: COLORS.teal, font: { bold: true, color: COLORS.white } };
overview.getRange("D5:H10").merge(true);
overview.getRange("D5:D10").values = [
  ["1. 包含 @萌友小鹿机器人 或 @隐蔽之裤#566925 的完整模板才进入候选。"],
  ["2. 已撤回消息不计分；统计始终读取消息当前有效状态。"],
  ["3. 同一参与者集合在十分钟内重复时，只保留最后一条。"],
  [result.trust_context
    ? "4. Trust 模式：精确/别名匹配，以及可归属到具体成员且可信度不低于 75% 的上下文或模糊匹配正式计分。"
    : "4. 严格模式：只有群昵称 # 前 ID 精确匹配或别名表命中才正式计分。"],
  ["5. 周末：1–8 分映射为 8–1 名；同行两人的分相加为两人本局积分。"],
  ["6. 工作日：第一至第八名直接获得 8–1 分，不叠加。"],
];
overview.getRange("D5:H10").format = {
  fill: "#F8FAFC",
  font: { color: COLORS.text },
  wrapText: true,
  borders: { preset: "outside", style: "thin", color: COLORS.line },
};
overview.getRange("D5:D10").format.rowHeight = 26;
overview.getRange("A:A").format.columnWidth = 22;
overview.getRange("B:B").format.columnWidth = 14;
overview.getRange("C:C").format.columnWidth = 4;
overview.getRange("D:H").format.columnWidth = 18;
overview.freezePanes.freezeRows(2);

await fs.mkdir(path.dirname(outputPath), { recursive: true });
await fs.mkdir(previewDir, { recursive: true });

const overviewCheck = await workbook.inspect({
  kind: "table",
  range: "概览!A1:H10",
  include: "values,formulas",
  tableMaxRows: 15,
  tableMaxCols: 10,
});

function parseInspectionNdjson(ndjson, label) {
  return String(ndjson ?? "")
    .split(/\r?\n/)
    .filter(Boolean)
    .map((line, index) => {
      try {
        return JSON.parse(line);
      } catch (error) {
        throw new Error(`${label} returned invalid NDJSON at line ${index + 1}: ${error.message}`);
      }
    });
}

const overviewInspectionRecords = parseInspectionNdjson(
  overviewCheck.ndjson,
  "Overview verification",
);
if (!overviewInspectionRecords.some((record) => record.kind === "table" && record.sheet === "概览")) {
  throw new Error("Workbook overview verification did not return the expected table.");
}
console.error("[Workbook] Overview verification passed.");

const errorCheck = await workbook.inspect({
  kind: "match",
  searchTerm: "#REF!|#DIV/0!|#VALUE!|#NAME\\?|#N/A",
  options: { useRegex: true, maxResults: 300 },
  summary: "final formula error scan",
});
const formulaInspectionRecords = parseInspectionNdjson(
  errorCheck.ndjson,
  "Formula verification",
);
const formulaErrors = formulaInspectionRecords.filter((record) => record.kind !== "notice");
const confirmedZeroMatches = formulaInspectionRecords.some(
  (record) => record.kind === "notice" && /matched\s+0\s+entries/i.test(String(record.message ?? "")),
);
if (formulaErrors.length) {
  console.error(errorCheck.ndjson);
  throw new Error(`Workbook formula verification found ${formulaErrors.length} error cell(s).`);
}
if (!confirmedZeroMatches) {
  console.error(errorCheck.ndjson);
  throw new Error("Workbook formula verification did not return an authoritative zero-error result.");
}
console.error("[Workbook] Formula verification passed: 0 error cells.");

const previewSheets = [
  "概览", "全部消息", "车次表", "名次表", "积分表", "待确认",
  ...(result.trust_context ? ["自动确认"] : []),
  "使用到的别名记录",
];
for (const [sheetIndex, sheetName] of previewSheets.entries()) {
  console.error(`[Workbook ${sheetIndex + 1}/${previewSheets.length}] Rendering ${sheetName}...`);
  const range = sheetName === "全部消息" ? "A1:I25" : sheetName === "车次表" ? `A1:${carLastColumn}12` : sheetName === "待确认" ? "A1:U22" : sheetName === "自动确认" ? "A1:S22" : undefined;
  const preview = await workbook.render({ sheetName, ...(range ? { range } : { autoCrop: "all" }), scale: 1, format: "png" });
  await fs.writeFile(
    path.join(previewDir, `${sheetName}.png`),
    new Uint8Array(await preview.arrayBuffer()),
  );
}

const carLeftLastColumn = columnName(Math.min(carHeaders.length - 1, 12));
const carLeft = await workbook.render({
  sheetName: "车次表",
  range: `A1:${carLeftLastColumn}12`,
  scale: 1,
  format: "png",
});
await fs.writeFile(
  path.join(previewDir, "车次表-左侧.png"),
  new Uint8Array(await carLeft.arrayBuffer()),
);
if (carHeaders.length > 13) {
  const carRight = await workbook.render({
    sheetName: "车次表",
    range: `N4:${carLastColumn}12`,
    scale: 1,
    format: "png",
  });
  await fs.writeFile(
    path.join(previewDir, "车次表-右侧.png"),
    new Uint8Array(await carRight.arrayBuffer()),
  );
}

console.error("[Workbook] Writing xlsx file...");
const output = await SpreadsheetFile.exportXlsx(workbook);
await output.save(outputPath);
console.error("[Workbook] Export complete.");
console.log(JSON.stringify({ outputPath, previewDir, sheets: workbook.worksheets.items.map((sheet) => sheet.name) }));
