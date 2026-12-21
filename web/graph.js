// Native, keyboard-accessible buttons over SVG paths. All labels are text nodes.
export default function ({parentElement, data}) {
  const root = parentElement.querySelector(".map")
  const info = parentElement.querySelector(".info")
  root.replaceChildren()
  const {steps, papers} = data
  const h = Math.max(330, Math.max(steps.length, papers.length) * 61 + 50)
  root.style.height = h + "px"
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg")
  svg.setAttribute("viewBox", "0 0 800 " + h)
  svg.setAttribute("preserveAspectRatio", "none")
  svg.setAttribute("aria-hidden", "true")
  root.append(svg)
  const edges = []
  const nodes = []
  function node(side, index, y, heading, text, detail) {
    const button = document.createElement("button")
    button.type = "button"
    button.className = side
    button.style.top = y + "px"
    const tag = document.createElement("small")
    tag.textContent = heading
    const title = document.createElement("span")
    title.textContent = text
    button.append(tag, title)
    button.title = text
    button.onclick = () => {
      const active = new Set([button])
      edges.forEach(({left, right, path}) => {
        const match = left === button || right === button
        path.classList.toggle("active", match)
        if (match) {
          active.add(left)
          active.add(right)
        }
      })
      nodes.forEach(n => {
        n.classList.toggle("dim", !active.has(n))
        n.setAttribute("aria-pressed", String(n === button))
      })
      info.replaceChildren()
      const name = document.createElement("strong")
      name.textContent = text
      const body = document.createElement("p")
      body.textContent = detail
      info.append(name, body)
      if (side === "paper") {
        const link = document.createElement("a")
        link.href = papers[index].url
        link.target = "_blank"
        link.rel = "noopener noreferrer"
        link.textContent = "Открыть публикацию ↗"
        info.append(link)
      }
    }
    root.append(button)
    nodes.push(button)
    return button
  }
  const yLeft = i => (i + .5) * h / steps.length
  const yRight = i => (i + .5) * h / papers.length
  const turns = steps.map((step,i) => node("step", i, yLeft(i),
    (i+1) + "  /  " + step.name, step.query,
    step.ids.length ? step.ids.map(id => papers.find(p => p.id === id).title).join(" · ") : "Совпадений нет"))
  const results = papers.map((p,j) => node("paper", j, yRight(j),
    (p.chosen ? "✓  В корпусе   ·   " : "") + p.id, p.title, p.quote))
  steps.forEach((step,i) => papers.forEach((paper,j) => {
    if (!step.ids.includes(paper.id)) return
    const path = document.createElementNS(svg.namespaceURI, "path")
    path.setAttribute("d", "M255 " + yLeft(i) + " C360 " + yLeft(i) + ",360 " + yRight(j) + ",464 " + yRight(j))
    svg.append(path)
    edges.push({left: turns[i], right: results[j], path})
  }))
  results[0]?.click()
}
