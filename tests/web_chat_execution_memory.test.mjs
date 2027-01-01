/**
 * Where a chat's tools act, across chats: the node and the folder a user picked
 * must survive opening another conversation.
 *
 * The map in the store (and in `grid.last-execution`) is the user's latest word
 * about each target - written when they pick a folder - while a chat's metadata
 * is the folder that chat last ran in, which can be much older. These pin the
 * two ways they were confused: a chat with no target of its own dragging the
 * user back onto the server, and an old chat's folder overwriting the one the
 * user had just chosen.
 */

import test from "node:test";
import assert from "node:assert/strict";
import { ChatController } from "../apps/web_chat/js/chat.js";
import { createStore } from "../apps/web_chat/js/lib/store.js";
import { api } from "../apps/web_chat/js/net/api.js";

/** A transcript that records what was drawn and whether it said "loading". */
function fakeTranscript() {
  return {
    rendered: [],
    loading: [],
    clear() {},
    render(messages) { this.rendered.push(messages[0]?.content ?? null); },
    setLoading(value) { this.loading.push(value); },
    adopt: () => false,
    resumable: () => false,
  };
}

/** Read chat *id* with this metadata; the execution endpoint never answers. */
function reading(metadata) {
  return {
    id: "chat",
    root: "chat",
    messages: [{ content: "hello" }],
    pending: [],
    metadata,
  };
}

async function openWith(store, metadata) {
  const originalGet = api.getConversation;
  const originalExecution = api.executionTarget;
  api.getConversation = async (id) => ({ ...reading(metadata), id });
  // The server's own answer is not what these tests are about: the chips must
  // already be right from the metadata and the memory.
  api.executionTarget = () => new Promise(() => {});
  try {
    const chat = new ChatController({ store, transcript: fakeTranscript() });
    await chat.openConversation("chat");
    return chat;
  } finally {
    api.getConversation = originalGet;
    api.executionTarget = originalExecution;
  }
}

test("opening a chat that names no node keeps the node on screen", async () => {
  const store = createStore({
    contextId: null,
    systems: [],
    conversations: [],
    executionTarget: "device:dev-1",
    executionWorkdir: "/root",
    executionWorkdirs: { "device:dev-1": "/root" },
  });
  // A chat made before the choice existed: its metadata says nothing about it.
  await openWith(store, {});
  assert.equal(store.get().executionTarget, "device:dev-1");
  assert.equal(store.get().executionWorkdir, "/root");
  assert.equal(store.get().executionWorkdirs["device:dev-1"], "/root");
});

test("an older chat's folder never overwrites the one the user just chose", async () => {
  // The user picked /root on the node; another chat of the same node still has
  // /root/GridWorkspace/lightllm from months ago in its metadata.
  const store = createStore({
    contextId: null,
    systems: [],
    conversations: [],
    executionTarget: "device:dev-1",
    executionWorkdir: "/root",
    executionWorkdirs: { "device:dev-1": "/root" },
  });
  await openWith(store, {
    execution_target: "device:dev-1",
    execution_workdir: "/root/GridWorkspace/lightllm",
    execution_workdirs: { "device:dev-1": "/root/GridWorkspace/lightllm", cloud: "" },
  });
  assert.equal(store.get().executionTarget, "device:dev-1");
  assert.equal(store.get().executionWorkdir, "/root");
  assert.equal(store.get().executionWorkdirs["device:dev-1"], "/root");
});

test("a chat fills in a target the page has never been on", async () => {
  const store = createStore({
    contextId: null,
    systems: [],
    conversations: [],
    executionTarget: "device:dev-1",
    executionWorkdir: "/root",
    executionWorkdirs: { "device:dev-1": "/root" },
  });
  await openWith(store, {
    execution_target: "device:dev-2",
    execution_workdir: "/srv/app",
    execution_workdirs: { "device:dev-2": "/srv/app" },
  });
  // The chat says where it works, so the chips follow it...
  assert.equal(store.get().executionTarget, "device:dev-2");
  assert.equal(store.get().executionWorkdir, "/srv/app");
  // ...and the other node keeps the folder the user left it in.
  assert.equal(store.get().executionWorkdirs["device:dev-2"], "/srv/app");
  assert.equal(store.get().executionWorkdirs["device:dev-1"], "/root");
});

test("a chat that says nothing keeps the folder of the node it is on", async () => {
  const store = createStore({
    contextId: null,
    systems: [],
    conversations: [],
    executionTarget: "device:dev-1",
    executionWorkdir: "/root",
    executionWorkdirs: { "device:dev-1": "/root" },
  });
  await openWith(store, { execution_target: "device:dev-1" });
  assert.equal(store.get().executionTarget, "device:dev-1");
  assert.equal(store.get().executionWorkdir, "/root");
});
