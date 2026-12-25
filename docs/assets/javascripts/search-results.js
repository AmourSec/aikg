(() => {
  "use strict"

  const result = document.querySelector('[data-md-component="search-result"]')
  if (!result || !window.component$) return

  // Material loads more rows on scroll. Compact rows can fit the initial batch
  // entirely on screen, leaving no scrollbar to request the remaining results.
  const batch = result.querySelector(".md-search-result__list")
  const list = batch.cloneNode(false)
  list.setAttribute("role", "list")
  list.hidden = false
  batch.replaceWith(list)

  window.component$.subscribe(({ ref, items }) => {
    if (ref !== result || !items) return

    const rows = items.map(([hit]) => {
      const row = batch.firstElementChild.cloneNode(true)
      const url = new URL(hit.location, __md_scope)
      url.searchParams.set("h", Object.keys(hit.terms).join(" "))
      row.querySelector("a").href = url.href
      row.querySelector("article").dataset.mdScore = hit.score
      row.querySelector("h1").innerHTML = hit.title
      return row
    })
    list.replaceChildren(...rows)
    result.parentElement.scrollTop = 0
  })
})()
