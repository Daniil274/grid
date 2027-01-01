/**
 * The bridge of the map -> scene -> office contract, run by the Python test
 * `tests/test_grid_office_contract.py`.
 *
 * It reads one real `map` payload (the JSON of `map_api._chats` / `_files` and
 * the sections around them), builds the canonical SceneModel and the office
 * model exactly as the browser does, and prints the few facts the backend
 * promised reach the screen: the chat's `last_step` / `subagents` /
 * `active_agents` as the scene kept them, the helpers and caption the office
 * drew from them, and the files zone's honest title/note.
 *
 * Nothing here decides whether the answer is good; the Python side asserts.
 */
import { readFileSync } from "node:fs";
import { createScene } from "../../apps/web_chat/js/grid/scene.js";
import { createOfficeModel } from "../../apps/web_chat/js/grid/office_model.js";

const map = JSON.parse(readFileSync(process.argv[2], "utf8"));
const scene = createScene(map);
const model = createOfficeModel(scene, { map });

const chatNode = scene.nodes.find((node) => node.kind === "chat") ?? null;
const chatModel = model.nodes.find((node) => node.kind === "chat") ?? null;
const helpers = model.nodes.filter((node) => node.kind === "subagent");
const fileZone = model.zones.find((zone) => zone.id === "zone:files") ?? null;

process.stdout.write(JSON.stringify({
  chat_item: chatNode?.item ?? null,
  chat_caption: chatModel?.caption ?? null,
  helper_count: helpers.length,
  helper_sources: helpers.map((helper) => helper.item?.source ?? null),
  helper_task_ids: helpers.map((helper) => helper.item?.task_id ?? null),
  file_zone_title: fileZone?.title ?? null,
  file_zone_note: fileZone?.note ?? null,
  files_count: model.counts?.files ?? null,
  map_files_available: map.files?.available ?? null,
  map_files_source: map.files?.source ?? null,
}));
