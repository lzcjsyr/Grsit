import assert from "node:assert/strict";
import test from "node:test";
import { canKeepOutputs, coverText, nextUnbound } from "../src/workflow.ts";

test("keep current only offers to retain affected recordings that exist", () => {
  const edit = { segments: [2] };
  const project = {
    state: { stale: { "3": edit } },
    opening: { audio: "intro.wav" },
    segments: [{ index: 1, audio: "1.wav" }, { index: 2, audio: null }],
  };
  assert.equal(canKeepOutputs(project, "3", true), false);
  edit.segments = [0, 2];
  assert.equal(canKeepOutputs(project, "3", false), false);
  assert.equal(canKeepOutputs(project, "3", true), true);
  edit.segments = [1, 2];
  assert.equal(canKeepOutputs(project, "3", false), true);
});

test("keeping a changed portrait copy requires both the main video and that copy", () => {
  const project = {
    state: { stale: {}, three_by_four_stale: true },
    ready: { "5": false }, exports: ["final_video_3x4.mp4"],
  };
  assert.equal(canKeepOutputs(project, "5", false), false);
  project.ready["5"] = true;
  assert.equal(canKeepOutputs(project, "5", false), true);
  project.exports = ["final_video.mp4"];
  assert.equal(canKeepOutputs(project, "5", false), false);
});

test("apply and continue skips bound segments and wraps once", () => {
  const project = { segments: [{ index: 1 }, { index: 2, binding: {} }, { index: 3 }] };
  assert.equal(nextUnbound(project, 1).index, 3);
  assert.equal(nextUnbound(project, 3).index, 1);
  project.segments[0].binding = {};
  assert.equal(nextUnbound(project, 3), undefined);
});

test("cover preview ignores blank candidates and prefers a dedicated cover title", () => {
  const project = {
    raw: { cover_titles: ["  "], video_titles: ["视频标题"], cover_subtitles: [" 副标题 "] },
    script: { cover_titles: ["封面标题"] },
  };
  assert.deepEqual(coverText(project), { title: "封面标题", subtitle: "副标题", quote: "" });
  assert.equal(coverText(null).title, "");
});
