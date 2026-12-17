// Crosshair + tooltip for the dashboard line charts. Data comes from the svg's data-chart
// attribute; every label is inserted with textContent.
for (const svg of document.querySelectorAll("svg.line-chart[data-chart]")) {
    const chart = JSON.parse(svg.dataset.chart);
    const tip = svg.parentElement.querySelector(".chart-tip");
    const hair = svg.querySelector(".crosshair");
    const dots = [...svg.querySelectorAll(".dot")];
    let current = -1;

    function show(index) {
        index = Math.max(0, Math.min(chart.xs.length - 1, index));
        current = index;
        const x = chart.xs[index];
        hair.setAttribute("x1", x);
        hair.setAttribute("x2", x);
        hair.setAttribute("visibility", "visible");
        chart.series.forEach((series, i) => {
            dots[i].setAttribute("cx", x);
            dots[i].setAttribute("cy", series.values[index].y);
            dots[i].setAttribute("visibility", "visible");
        });
        const head = document.createElement("b");
        head.textContent = chart.spans[index];
        const rows = chart.series.map((series) => {
            const row = document.createElement("div");
            const swatch = document.createElement("span");
            swatch.className = "swatch " + series.cls;
            const value = series.values[index];
            row.append(swatch, document.createTextNode(`${series.name}  ${value.text || value.size}`));
            return row;
        });
        tip.replaceChildren(head, ...rows);
        tip.hidden = false;
        const box = svg.getBoundingClientRect();
        const left = (x / svg.viewBox.baseVal.width) * box.width;
        const flip = left > box.width * 0.6;
        tip.style.left = flip ? "" : `${left + 14}px`;
        tip.style.right = flip ? `${box.width - left + 14}px` : "";
    }

    function hide() {
        current = -1;
        tip.hidden = true;
        hair.setAttribute("visibility", "hidden");
        dots.forEach((dot) => dot.setAttribute("visibility", "hidden"));
    }

    function nearest(event) {
        const point = svg.createSVGPoint();
        point.x = event.clientX;
        point.y = event.clientY;
        const x = point.matrixTransform(svg.getScreenCTM().inverse()).x;
        let best = 0;
        chart.xs.forEach((value, i) => { if (Math.abs(value - x) < Math.abs(chart.xs[best] - x)) best = i; });
        return best;
    }

    svg.addEventListener("pointermove", (event) => show(nearest(event)));
    svg.addEventListener("pointerleave", hide);
    svg.addEventListener("blur", hide);
    svg.addEventListener("focus", () => show(chart.xs.length - 1));
    svg.addEventListener("keydown", (event) => {
        const moves = { ArrowLeft: -1, ArrowRight: 1, Home: -Infinity, End: Infinity };
        if (event.key === "Escape") return hide();
        if (!(event.key in moves)) return;
        event.preventDefault();
        const base = current < 0 ? chart.xs.length - 1 : current;
        show(Number.isFinite(moves[event.key]) ? base + moves[event.key] : (moves[event.key] < 0 ? 0 : chart.xs.length - 1));
    });
}
