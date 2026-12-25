"use strict"

const assert = require("node:assert/strict")
const fs = require("node:fs")
const path = require("node:path")
const { test } = require("node:test")
const vm = require("node:vm")

const source = fs.readFileSync(
  path.join(__dirname, "../docs/assets/javascripts/workers/aikg-search.js"),
  "utf8",
)

// Feed the same grouped hits and messages that Material sends before rendering.
function runSearch(query, docs, items) {
  const listeners = []
  let result
  const self = {
    location: { search: "?search.1234abcd.min.js" },
    addEventListener(type, listener) {
      if (type === "message") listeners.push(listener)
    },
    postMessage(message) {
      result = structuredClone(message.data)
    },
  }
  vm.runInNewContext(source, { self, importScripts() {} })
  for (const data of [{ type: 0, data: { docs } }, { type: 2, data: query }]) {
    for (const listener of listeners) listener({ data })
  }
  self.postMessage({ type: 3, data: { items, suggest: ["cache"] } })
  return result
}

test("exact, prefix, other title hits and full-text matches rank before pagination", () => {
  const docs = [
    { location: "page/", title: "KV Cache" },
    { location: "intro/", title: "KV Cache 入门" },
    { location: "cost/", title: "理解 KV Cache 开销" },
    { location: "prefix/", title: "Prefix Cache" },
    { location: "other/", title: "TensorRT-LLM" },
  ]
  const section = { location: "other/#paged", title: "Paged KV Cache", score: 999,
    text: "<p>long excerpt</p>", terms: { kv: true, cache: true } }
  const items = [[section, docs[4]], ...docs.slice(0, 4).reverse().map(doc => [
    { ...doc, text: "summary", terms: { kv: false, cache: true }, score: 10 },
  ])]
  const result = runSearch("kv  CACHE", docs, items)
  assert.deepEqual(result.items.map(([hit]) => hit.location),
    ["page/", "intro/", "cost/", "prefix/", "other/#paged"])
  assert.equal(result.items[0][0].title, "<mark>KV</mark> <mark>Cache</mark>")
  assert.deepEqual(result.items[3][0].terms, { cache: true })
  assert.equal(result.items[4][0].title, "TensorRT-LLM")
  assert.deepEqual(result.items[4][0].terms, { kv: true, cache: true })
  assert.ok(result.items.every(group => group.length === 1 && group[0].text === ""))
  assert.deepEqual(result.suggest, ["cache"])
})

test("Chinese substrings and separated words match even when tokenization missed them", () => {
  const docs = [
    { location: "long/", title: "训练与推理性能优化" },
    { location: "short/", title: "量化推理" },
    { location: "both/", title: "MoE 模型推理优化" },
  ]
  const result = runSearch("推理", docs, [])
  assert.equal(result.items[0][0].title, "量化<mark>推理</mark>")
  assert.equal(result.items.length, 3)
  const mixed = runSearch("moe 推理", docs, [])
  assert.equal(mixed.items.length, 1)
  assert.equal(mixed.items[0][0].title, "<mark>MoE</mark> 模型<mark>推理</mark>优化")
})

test("body-only hits retain relevance and anchors, including the home page", () => {
  const docs = [{ location: "", title: "首页" }, { location: "a/", title: "入门" }]
  const items = [[{ location: "#abc", score: 1, terms: { abc: true } }, docs[0]],
    [{ location: "a/#abc", score: 10, terms: { abc: true } }, docs[1]]]
  assert.deepEqual(runSearch("abc", docs, items).items.map(([hit]) => hit.location),
    ["a/#abc", "#abc"])
})

test("punctuation is literal and empty or restricted searches do not add results", () => {
  const docs = [{ location: "a/", title: "C++ 与 C &amp; GPU" }]
  assert.equal(runSearch("C++", docs, []).items[0][0].title, "<mark>C++</mark> 与 C &amp; GPU")
  for (const query of ["", "  ", "[", "title:GPU", "GPU -C", "GPU*"]) {
    assert.deepEqual(runSearch(query, docs, []).items, [])
  }
})

test("mixed title and section hits keep the matching anchor and both terms", () => {
  const page = { location: "prefix/", title: "Prefix Cache" }
  const section = {
    location: "prefix/#eviction",
    title: "Eviction",
    score: 100,
    terms: { prefix: false, eviction: true },
  }
  const result = runSearch("prefix eviction", [page], [[section, page]])
  const [[hit]] = result.items
  assert.equal(hit.title, "<mark>Prefix</mark> Cache")
  assert.equal(hit.location, "prefix/#eviction")
  assert.deepEqual(hit.terms, { prefix: true, eviction: true })
})

test("title highlighting treats markup and special characters as text", () => {
  const page = { location: "code/", title: "<code>a.b</code> &lt;img&gt; axb" }
  const [[hit]] = runSearch("a.b", [page], []).items
  assert.equal(hit.title, "<mark>a.b</mark> &lt;img&gt; axb")
})
