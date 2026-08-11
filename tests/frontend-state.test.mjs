import assert from "node:assert/strict";
import test from "node:test";

import {
  alignReferenceText,
  alignReferenceSegments,
  completeReportGroups,
  dedupeReferences,
  materialMatchesLibraryFilter,
  mergeTaskCenterItems,
  mergeIssuesByLocation,
  nextEvaluationState,
  paginateItems,
  parseModelReviewPayload,
  promptDefaultState,
  sortByTimestamp,
  swapBilingualPairs,
  withProviderLabel,
} from "../app/catti-state.ts";

test("time sorting is stable and does not mutate the source list", () => {
  const source = [
    { id: "missing", created_at: undefined },
    { id: "new", created_at: "2026-08-11T08:00:00Z" },
    { id: "old-a", created_at: "2026-08-01T08:00:00Z" },
    { id: "old-b", created_at: "2026-08-01T08:00:00Z" },
  ];

  assert.deepEqual(
    sortByTimestamp(source, "newest", (item) => item.created_at).map(
      (item) => item.id,
    ),
    ["new", "old-a", "old-b", "missing"],
  );
  assert.deepEqual(
    sortByTimestamp(source, "oldest", (item) => item.created_at).map(
      (item) => item.id,
    ),
    ["old-a", "old-b", "new", "missing"],
  );
  assert.deepEqual(source.map((item) => item.id), [
    "missing",
    "new",
    "old-a",
    "old-b",
  ]);
});

test("pagination clamps invalid pages and keeps an empty list on page one", () => {
  assert.deepEqual(paginateItems([1, 2, 3, 4, 5], 9, 2), {
    items: [5],
    page: 3,
    pageSize: 2,
    totalItems: 5,
    totalPages: 3,
  });
  assert.deepEqual(paginateItems([], 3, 0), {
    items: [],
    page: 1,
    pageSize: 1,
    totalItems: 0,
    totalPages: 1,
  });
});

test("task-center refresh retains a locally queued evaluation and rejects stale status snapshots", () => {
  const queued = {
    id: "evaluation-1",
    status: "queued",
    created_at: "2026-08-12T08:00:00Z",
    updated_at: "2026-08-12T08:00:00Z",
  };
  const staleServerList = [
    {
      id: "pdf-history",
      status: "completed",
      created_at: "2026-08-11T08:00:00Z",
      updated_at: "2026-08-11T08:00:00Z",
    },
  ];

  const retained = mergeTaskCenterItems([queued], staleServerList);
  assert.deepEqual(retained.map((task) => task.id), ["evaluation-1", "pdf-history"]);

  const completed = mergeTaskCenterItems(retained, [
    {
      ...queued,
      status: "completed",
      updated_at: "2026-08-12T08:01:00Z",
    },
  ]);
  assert.equal(completed.find((task) => task.id === "evaluation-1")?.status, "completed");

  const afterLateResponse = mergeTaskCenterItems(completed, [queued]);
  assert.equal(
    afterLateResponse.find((task) => task.id === "evaluation-1")?.status,
    "completed",
  );
});

test("personal prompt defaults override the official fallback without showing two active defaults", () => {
  const official = {
    id: "official-reference-zh-ja",
    purpose: "reference_translation",
    language_pair: "zh-ja",
    scope: "official",
    status: "current",
    is_default: 1,
  };
  const custom = {
    id: "custom-reference-zh-ja",
    purpose: "reference_translation",
    language_pair: "zh-ja",
    scope: "custom",
    status: "current",
    is_default: 1,
  };

  assert.equal(promptDefaultState([official, custom], official), "official_fallback");
  assert.equal(promptDefaultState([official, custom], custom), "personal_active");
  assert.equal(promptDefaultState([official], official), "official_active");
});

test("model result issues keep their provider label when opened", () => {
  assert.deepEqual(
    withProviderLabel([{ category: "准确性", reason: "测试" }], "Deepseek"),
    [{ category: "准确性", reason: "测试", provider_label: "Deepseek" }],
  );
});

test("model review payload keeps every saved issue, strength and dimension", () => {
  const review = parseModelReviewPayload({
    provider_label: "LIARY",
    dimensions_json: JSON.stringify({ accuracy: 81, completeness: 79 }),
    issues_json: JSON.stringify(
      Array.from({ length: 5 }, (_, index) => ({
        category: "准确性",
        reason: `问题 ${index + 1}`,
      })),
    ),
    strengths_json: JSON.stringify(["优点 1", "优点 2", "优点 3"]),
  });

  assert.equal(review.issues.length, 5);
  assert.equal(review.strengths.length, 3);
  assert.deepEqual(review.dimensions, { accuracy: 81, completeness: 79 });
  assert.ok(review.issues.every((issue) => issue.provider_label === "LIARY"));
});

test("model review payload repairs legacy character-split strengths", () => {
  const review = parseModelReviewPayload({
    provider_label: "Deepseek",
    strengths_json: JSON.stringify(Array.from("译文整体流畅，信息完整。")),
  });

  assert.deepEqual(review.strengths, ["译文整体流畅，信息完整。"]);
});

test("model review payload accepts a relay strength string as one item", () => {
  const review = parseModelReviewPayload({
    provider_label: "Relay",
    strengths_json: JSON.stringify("译文整体流畅，信息完整。"),
  });

  assert.deepEqual(review.strengths, ["译文整体流畅，信息完整。"]);
});

test("report display keeps every consensus and disagreement group", () => {
  const groups = completeReportGroups({
    consensus: Array.from({ length: 5 }, (_, index) => ({ id: `c-${index}` })),
    disagreements: Array.from(
      { length: 6 },
      (_, index) => ({ id: `d-${index}` }),
    ),
  });

  assert.equal(groups.consensus.length, 5);
  assert.equal(groups.disagreements.length, 6);
});

test("overlapping model issues become one highlight with separate evidence", () => {
  const merged = mergeIssuesByLocation([
    {
      provider_label: "Deepseek",
      severity: "minor",
      category: "准确性",
      source_quote: "领跑全品类",
      target_quote: "最も高い輸出台数を記録",
      source_start: 5,
      source_end: 11,
      target_start: 20,
      target_end: 32,
      reason: "DeepSeek 的判断",
    },
    {
      provider_label: "LIARY",
      severity: "major",
      category: "准确性",
      source_quote: "清洁机器人领跑全品类",
      target_quote: "出口額140億元で、最も高い輸出台数を記録しました",
      source_start: 0,
      source_end: 11,
      target_start: 8,
      target_end: 36,
      reason: "LIARY 的判断",
    },
  ]);

  assert.equal(merged.length, 1);
  assert.equal(merged[0].severity, "major");
  assert.deepEqual(
    merged[0].provider_evidence.map((item) => [item.provider, item.issue.reason]),
    [
      ["Deepseek", "DeepSeek 的判断"],
      ["LIARY", "LIARY 的判断"],
    ],
  );
});

test("different issue categories need overlap on both sides before merging", () => {
  const merged = mergeIssuesByLocation([
    {
      provider_label: "Deepseek",
      category: "专名",
      source_start: 42,
      source_end: 46,
      target_start: 46,
      target_end: 50,
    },
    {
      provider_label: "LIARY",
      category: "自然度",
      source_start: 81,
      source_end: 90,
      target_start: 37,
      target_end: 70,
    },
  ]);

  assert.equal(merged.length, 2);
});

test("a failed evaluation keeps the previous completed report visible", () => {
  const previous = {
    run: { id: "ok", status: "completed" },
    report: { status: "completed", total: 88 },
  };
  const failed = {
    run: { id: "failed", status: "failed" },
    report: { status: "failed", total: null },
  };

  assert.deepEqual(nextEvaluationState(previous, failed), {
    evaluation: previous,
    latestRun: failed,
    annotationMode: true,
    completed: false,
  });
});

test("a completed evaluation replaces the report and enters annotation mode", () => {
  const completed = {
    run: { id: "new", status: "completed" },
    report: { status: "completed", total: 91 },
  };

  assert.deepEqual(nextEvaluationState(null, completed), {
    evaluation: completed,
    latestRun: completed,
    annotationMode: true,
    completed: true,
  });
});

test("reference results are scoped and deduplicated by generated result id", () => {
  assert.deepEqual(
    dedupeReferences([
      { id: "official", kind: "reference" },
      { id: "generated", generation_result_id: "result-1" },
      { id: "duplicate", generation_result_id: "result-1" },
    ]).map((item) => item.id),
    ["official", "generated"],
  );
});

test("library filters combine ownership, visibility, reference and direction", () => {
  const material = {
    title: "公共中译日练习",
    topic: "教育",
    source_name: "测试来源",
    is_owner: false,
    visibility: "public",
    status: "published",
    language_pair: "zh-ja",
    references: [{ id: "ref" }],
  };

  assert.equal(materialMatchesLibraryFilter(material, "public", "教育"), true);
  assert.equal(materialMatchesLibraryFilter(material, "mine", ""), false);
  assert.equal(materialMatchesLibraryFilter(material, "reference", ""), true);
  assert.equal(materialMatchesLibraryFilter(material, "zh-ja", ""), true);
  assert.equal(materialMatchesLibraryFilter(material, "ja-zh", ""), false);
});

test("reference text aligns to source segments and exposes unmatched overflow", () => {
  assert.deepEqual(
    alignReferenceText("译文一。\n\n译文二。\n\n额外段。", [
      { id: "s1" },
      { id: "s2" },
    ]),
    [
      { segment_id: "s1", sort_order: 0, text: "译文一。", matched: true },
      { segment_id: "s2", sort_order: 1, text: "译文二。", matched: true },
      { segment_id: null, sort_order: 2, text: "额外段。", matched: false },
    ],
  );
});

test("legacy reference segments recover missing source ids by position", () => {
  assert.deepEqual(
    alignReferenceSegments(
      [
        { segment_id: null, sort_order: 0, text: "译文一。", matched: false },
        { segment_id: null, sort_order: 1, text: "译文二。", matched: false },
        { segment_id: null, sort_order: 2, text: "额外段。", matched: false },
      ],
      "",
      [{ id: "s1" }, { id: "s2" }],
    ),
    [
      { segment_id: "s1", sort_order: 0, text: "译文一。", matched: true },
      { segment_id: "s2", sort_order: 1, text: "译文二。", matched: true },
      { segment_id: null, sort_order: 2, text: "额外段。", matched: false },
    ],
  );
});

test("bilingual calibration can swap source and reference consistently", () => {
  assert.deepEqual(
    swapBilingualPairs([
      {
        id: "pair-1",
        source_text: "中文原文",
        reference_text: "日本語訳",
        source_language: "zh",
        target_language: "ja",
        included: true,
      },
    ]),
    [
      {
        id: "pair-1",
        source_text: "日本語訳",
        reference_text: "中文原文",
        source_language: "ja",
        target_language: "zh",
        included: true,
      },
    ],
  );
});
