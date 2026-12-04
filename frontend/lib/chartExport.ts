/** Save the Recharts graphs on a page as an A4 PDF (no extra dependency). */
import { buildPdf, type JpegPage } from "@/lib/pdf";

export type ExportChart = {
  title: string;
  /** Element wrapping one Recharts chart. */
  el: HTMLElement;
  /** Drawn under the chart, since an HTML legend is not part of the SVG. */
  legend?: { label: string; color: string }[];
};

const STYLE_PROPS = [
  "fill", "stroke", "stroke-width", "stroke-dasharray", "stroke-opacity", "fill-opacity",
  "opacity", "font-family", "font-size", "font-weight",
];

/** CSS variables and classes don't survive serialisation, so copy computed styles onto a clone. */
function svgToImage(svg: SVGSVGElement, width: number, height: number): Promise<HTMLImageElement> {
  const clone = svg.cloneNode(true) as SVGSVGElement;
  const source = [svg, ...Array.from(svg.querySelectorAll("*"))];
  const target = [clone, ...Array.from(clone.querySelectorAll("*"))] as SVGElement[];
  source.forEach((node, i) => {
    const computed = getComputedStyle(node);
    STYLE_PROPS.forEach((p) => target[i].style.setProperty(p, computed.getPropertyValue(p)));
  });
  clone.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  clone.setAttribute("width", String(width));
  clone.setAttribute("height", String(height));
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("Could not render a chart for download."));
    img.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(new XMLSerializer().serializeToString(clone))}`;
  });
}

export async function downloadChartsPdf(charts: ExportChart[], subtitle: string, filename: string): Promise<void> {
  const PAD = 32;
  const LINE = 20;
  const HEADER = 70;
  const parts = await Promise.all(charts.map(async (c) => {
    const svg = c.el.querySelector<SVGSVGElement>(".recharts-wrapper > svg");
    if (!svg) return null;
    const { width, height } = svg.getBoundingClientRect();
    return { ...c, width, height, img: await svgToImage(svg, width, height) };
  }));
  const ready = parts.filter((p) => p !== null);
  if (!ready.length) throw new Error("There are no charts to download for these filters.");

  // Layout is in screen pixels on a page with A4 proportions.
  const pageW = Math.max(...ready.map((p) => p.width)) + PAD * 2;
  const pageH = Math.round(pageW * Math.SQRT2);
  const scale = 2; // sharper text
  const font = getComputedStyle(document.body).fontFamily;
  const pages: HTMLCanvasElement[] = [];
  let ctx!: CanvasRenderingContext2D;
  let y = 0;

  const text = (value: string, x: number, at: number, size: number, color: string, weight = 400) => {
    ctx.font = `${weight} ${size}px ${font}`;
    ctx.fillStyle = color;
    ctx.fillText(value, x, at, pageW - x - PAD);
  };
  const newPage = () => {
    const canvas = document.createElement("canvas");
    canvas.width = pageW * scale;
    canvas.height = pageH * scale;
    const next = canvas.getContext("2d");
    if (!next) throw new Error("This browser cannot create the PDF.");
    ctx = next;
    ctx.scale(scale, scale);
    ctx.fillStyle = "#ffffff";
    ctx.fillRect(0, 0, pageW, pageH);
    pages.push(canvas);
    y = PAD;
  };

  newPage();
  text("Revenue report", PAD, y + 20, 20, "#111827", 700);
  text(subtitle, PAD, y + 42, 13, "#6b7280");
  y += HEADER;
  let chartsOnPage = 0;

  for (const p of ready) {
    const legend = p.legend ?? [];
    const extra = 36 + legend.length * LINE;
    // A chart too tall for one page is shrunk to fit rather than cut off.
    const fit = Math.min(1, (pageH - PAD * 2 - HEADER - extra) / p.height);
    const block = extra + p.height * fit;
    if (chartsOnPage && y + block > pageH - PAD) {
      newPage();
      chartsOnPage = 0;
    }
    text(p.title, PAD, y + 22, 15, "#111827", 600);
    y += 36;
    ctx.drawImage(p.img, PAD, y, p.width * fit, p.height * fit);
    y += p.height * fit;
    for (const item of legend) {
      ctx.fillStyle = item.color;
      ctx.fillRect(PAD, y + 5, 10, 10);
      text(item.label, PAD + 18, y + 15, 13, "#374151");
      y += LINE;
    }
    y += PAD;
    chartsOnPage++;
  }

  const jpegs: JpegPage[] = pages.map((canvas) => ({
    width: canvas.width,
    height: canvas.height,
    jpeg: Uint8Array.from(atob(canvas.toDataURL("image/jpeg", 0.92).split(",")[1]), (ch) => ch.charCodeAt(0)),
  }));
  const url = URL.createObjectURL(new Blob([buildPdf(jpegs)], { type: "application/pdf" }));
  const a = document.createElement("a");
  a.href = url;
  a.download = filename;
  a.click();
  URL.revokeObjectURL(url);
}
