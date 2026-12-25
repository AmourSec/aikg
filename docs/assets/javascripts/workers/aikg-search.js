"use strict"

// Material sends the complete set of page groups here, before the UI paginates.
let pages = []
let query = ""
self.addEventListener("message", ({ data: message }) => {
  if (message.data?.docs) {
    pages = message.data.docs
      .filter(doc => !doc.location.includes("#"))
      .map(({ location, title }) => ({
        location,
        title: title.replace(/<[^>]*>|\u200b/g, "")
          .replaceAll("&lt;", "<").replaceAll("&gt;", ">").replaceAll("&amp;", "&"),
      }))
  } else if (typeof message.data === "string") {
    query = message.data.trim().toLowerCase().replace(/\s+/g, " ")
  }
})

function escapeHtml(text) {
  return text.replaceAll("&", "&amp;").replaceAll("<", "&lt;").replaceAll(">", "&gt;")
}

function highlight(title, matches) {
  if (!matches.length) return escapeHtml(title)
  const pattern = [...matches].sort((a, b) => b.length - a.length)
    .map(word => word.replace(/[.*+?^${}()|[\]\\]/g, "\\$&")).join("|")
  return title.split(new RegExp(`(${pattern})`, "gi"))
    .map((part, i) => i % 2 ? `<mark>${escapeHtml(part)}</mark>` : escapeHtml(part))
    .join("")
}

function rankResults(items) {
  if (!query) return []

  // Leave field filters, exclusions, wildcards and other operators to Lunr.
  const advanced = /(?:^| )(?:[+-]|(?:title|text|tags):)|["*~^]/.test(query)
  const words = [...new Set(query.split(/[ -]+/).filter(Boolean))]
  const bestHits = new Map(items.map(([hit]) => [hit.location.split("#")[0], hit]))
  const results = []
  for (const page of pages) {
    const best = bestHits.get(page.location)
    const title = page.title.toLowerCase()
    const found = Object.keys(best?.terms || {}).filter(key => key && best.terms[key])
    const terms = advanced ? found : words
    const matches = terms.filter(word => title.includes(word))
    const fullTitleMatch = matches.length > 0 && matches.length === terms.length
    // A literal title match can be inside a Chinese token that Lunr missed.
    if (!best && !fullTitleMatch) continue

    const phrase = title === query ? 3 : title.startsWith(query) ? 2 : title.includes(query) ? 1 : 0
    const matched = fullTitleMatch ? matches : [...matches, ...found]
    results.push({
      phrase,
      count: matches.length,
      length: matches.length ? title.length : 0,
      score: best?.score || 0,
      hit: {
        title: highlight(page.title, matches),
        location: fullTitleMatch ? page.location : best.location,
        text: "",
        terms: Object.fromEntries(matched.map(word => [word, true])),
      },
    })
  }

  results.sort((a, b) => b.phrase - a.phrase || b.count - a.count ||
    a.length - b.length || b.score - a.score)
  return results.map(({ hit }, i) => [{ ...hit, score: results.length - i }])
}

const send = self.postMessage.bind(self)
self.postMessage = message => {
  if (message.data?.items) message.data.items = rankResults(message.data.items)
  send(message)
}

const worker = self.location.search.slice(1)
if (!/^search\.[a-f0-9]+\.min\.js$/.test(worker)) throw new Error("Invalid search worker")
importScripts(worker)
