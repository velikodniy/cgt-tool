import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";
import { resolve } from "node:path";
import { pathToFileURL } from "node:url";
import { startApp } from "./app.mjs";

async function loadWasm(directory) {
  const moduleUrl = pathToFileURL(resolve(directory, "cgt_wasm.js"));
  const bindings = await import(moduleUrl.href);
  if (typeof bindings.default === "function") {
    await bindings.default({
      module_or_path: await readFile(new URL("./cgt_wasm_bg.wasm", moduleUrl)),
    });
    return bindings;
  }
  // The CommonJS Node.js target initializes itself when imported.
  return { ...bindings.default, default() {} };
}

const packageDirectory = process.env.CGT_WASM_TEST_PKG;
const wasm = packageDirectory ? await loadWasm(packageDirectory) : null;
const wasmTest = { skip: !wasm && "Set CGT_WASM_TEST_PKG to a wasm-pack build" };

function element(acceptHtml = false) {
  const listeners = new Map();
  return {
    children: [],
    classList: { add() {}, remove() {} },
    addEventListener(type, listen) {
      listeners.set(type, listen);
    },
    click() {
      return listeners.get("click")({ preventDefault() {} });
    },
    setAttribute() {},
    append(...children) {
      this.children.push(...children);
    },
    appendChild(child) {
      this.children.push(child);
    },
    get innerHTML() {
      return this.html ?? "";
    },
    set innerHTML(value) {
      if (acceptHtml) { this.html = value; return; }
      assert.fail("Toast content must not use innerHTML");
    },
  };
}

async function loadApp(bindings = {}) {
  const elements = new Map();
  const document = {
    createElement: () => element(),
    defaultView: { setTimeout() {} },
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, element(id === "output"));
      return elements.get(id);
    },
  };
  await startApp(document, { default() {}, ...bindings });
  document.getElementById("toastContainer").children.length = 0;
  return document;
}

test("parser errors remain text in toast messages", async (t) => {
  const message = 'Parsing error: <img src=x onerror="document.body.dataset.injected=1"> & text';
  t.mock.method(console, "error", () => {});
  const document = await loadApp({ parse_transactions() { throw message; } });
  document.getElementById("input").value = "invalid transaction";
  document.getElementById("btnParse").click();

  const [toast] = document.getElementById("toastContainer").children;
  assert.equal(toast.className, "toast error");
  assert.equal(toast.children.length, 2);
  assert.equal(toast.children[0].textContent, "✕");
  assert.equal(toast.children[1].textContent, `Failed to parse: ${message}`);
  assert.equal(document.getElementById("output").textContent, `Error: ${message}`);
});

test("income-only year cards show income and tax paid", wasmTest, async () => {
  const document = await loadApp(wasm);
  document.getElementById("input").value = "2024-06-01 DIVIDEND AAPL TOTAL 42.5 TAX 6.75";
  document.getElementById("btnReport").click();
  const html = document.getElementById("output").innerHTML;
  assert.ok(html.includes("Dividend Income"));
  assert.ok(html.includes("£42.50"));
  assert.ok(html.includes("Dividend Tax Paid"));
  assert.ok(html.includes("£6.75"));
});

test("report cards preserve large pennies and fractional unit costs", wasmTest, async () => {
  const document = await loadApp(wasm);
  document.getElementById("input").value = `
2024-01-01 BUY TEST 0.001 @ 20
2024-06-01 SELL TEST 0.001 @ 9007199254740993290
`;
  document.getElementById("btnReport").click();
  const html = document.getElementById("output").innerHTML;
  assert.ok(html.includes("£9,007,199,254,740,993.27"));
  assert.ok(html.includes("0.001 shares @ £20.00"));
});

test("all actions pass the original DSL, including leading blank lines", async () => {
  const calls = [];
  const run = (id, result) => (...args) => {
    calls.push([id, ...args]);
    return JSON.stringify(result);
  };
  const document = await loadApp({
    calculate_display: run("btnReport", {}),
    calculate_tax: run("btnCalculate", {}),
    parse_transactions: run("btnParse", []),
    validate_dsl: run("btnValidate", { is_valid: true, warnings: [] }),
  });
  const input = "\n\n  2024-06-01 BUY AAPL 1 @ 10\n  ";
  document.getElementById("input").value = input;
  document.getElementById("taxYear").value = "2024";
  document.getElementById("yearCheckbox").checked = true;
  for (const id of ["btnReport", "btnCalculate", "btnParse", "btnValidate"]) {
    document.getElementById(id).click();
  }
  assert.deepEqual(calls, [
    ["btnReport", input, 2024],
    ["btnCalculate", input, 2024],
    ["btnParse", input],
    ["btnValidate", input],
  ]);
});

for (const [id, binding] of [["btnReport", "calculate_display"], ["btnCalculate", "calculate_tax"]]) {
  test(`${id} requires a complete, in-range year only when checked`, async () => {
    const calls = [];
    const document = await loadApp({
      [binding]: (_input, year) => {
        calls.push(year);
        return "{}";
      },
    });
    document.getElementById("input").value = "2024-06-01 BUY AAPL 1 @ 10";
    const checkbox = document.getElementById("yearCheckbox");
    const year = document.getElementById("taxYear");
    const button = document.getElementById(id);
    const toasts = document.getElementById("toastContainer").children;
    checkbox.checked = true;

    for (const invalid of ["", "2024.5", "2024junk", "2e3", "1899", "2101"]) {
      year.value = invalid;
      button.click();
      assert.deepEqual(calls, [], `year ${JSON.stringify(invalid)} reached WASM`);
      assert.match(toasts.at(-1).children[1].textContent, /whole tax year from 1900 to 2100/);
    }

    for (const valid of ["1900", "2100"]) {
      year.value = valid;
      button.click();
    }
    checkbox.checked = false;
    year.value = "2024.5";
    button.click();
    assert.deepEqual(calls, [1900, 2100, null]);
  });
}

test("report action consumes WASM display data and JSON action retains exact data", wasmTest, async () => {
  const document = await loadApp(wasm);
  const input = await readFile(new URL("../tests/renderers/holding_precision.cgt", import.meta.url), "utf8") + `
2024-01-01 BUY UNIT 100 @ 1.001
2024-06-01 SELL UNIT 100 @ 1.005
2024-06-01 DIVIDEND UNIT TOTAL 42.5 TAX 6.75
`;
  document.getElementById("input").value = input;
  document.getElementById("taxYear").value = "2024";
  document.getElementById("yearCheckbox").checked = true;
  document.getElementById("btnReport").click();
  const html = document.getElementById("output").innerHTML;
  assert.ok(html.includes("£10.00"), html);
  assert.ok(html.includes("£100.01"), html);
  assert.ok(!html.includes("£100.00"), html);
  assert.ok(html.includes("£100.50"), html);
  assert.ok(html.includes("£42.50"), html);
  const display = JSON.parse(wasm.calculate_display(input, 2024));
  for (const note of display.notes) assert.ok(html.includes(note.text), note.text);
  assert.equal(display.tax_years[0].disposals[0].sale_unit_price, "£1.005");
  assert.ok(!html.includes("SA108 Box"));
  document.getElementById("btnCalculate").click();
  const calculation = JSON.parse(document.getElementById("output").textContent);
  const holding = calculation.holdings.find((row) => row.ticker === "FRACTION");
  assert.equal(holding.total_cost, "10.0005");
  assert.equal(Object.hasOwn(holding, "average_cost"), false);
  assert.equal(Object.hasOwn(holding, "unit_cost"), false);
  assert.equal(Object.hasOwn(calculation, "notes"), false);
});

test("canonical browser example parses, validates, and reports in Node.js", wasmTest, async () => {
  const document = await loadApp(wasm);
  document.getElementById("input").value = await readFile(new URL("./example.cgt", import.meta.url), "utf8");
  const output = document.getElementById("output");

  document.getElementById("btnParse").click();
  const [first] = JSON.parse(output.textContent);
  assert.deepEqual(first.price, { amount: "120.00", currency: "USD" });

  document.getElementById("btnValidate").click();
  assert.deepEqual(JSON.parse(output.textContent), { is_valid: true, errors: [], warnings: [] });

  document.getElementById("btnCalculate").click();
  const { tax_years: years } = JSON.parse(output.textContent);
  assert.deepEqual(years.map((year) => [year.period, year.taxable_gain]), [
    ["2023/24", "0"],
    ["2024/25", "1728.79"],
  ]);
  const rules = years.flatMap((year) => year.disposals.flatMap((sale) => sale.matches.map((match) => match.rule)));
  assert.deepEqual(new Set(rules), new Set(["SameDay", "BedAndBreakfast", "Section104"]));

  document.getElementById("btnReport").click();
  assert.match(output.innerHTML, /£1,728\.79/);
});

test("prepared report text remains escaped at the HTML boundary", async () => {
  const notes = [{ text: '<img src=x onerror="alert(1)"> & text' }];
  const document = await loadApp({ calculate_display: () => JSON.stringify({ notes }) });
  document.getElementById("input").value = "2024-06-01 BUY AAPL 1 @ 10";
  document.getElementById("btnReport").click();
  const html = document.getElementById("output").innerHTML;
  assert.ok(html.includes('&lt;img src=x onerror="alert(1)"&gt; &amp; text'));
  assert.ok(!html.includes("<img"));
});
