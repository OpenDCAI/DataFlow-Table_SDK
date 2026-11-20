/**
 * Minimal syntax tokenizer for the code workbench (Python + SQL).
 *
 * Why hand-rolled: the panel only ever shows two languages, and the goal is a
 * readable colour pass — not a compiler. A real highlighter (Prism/hljs) would
 * add 50–200 kB to a bundle that already ships ECharts. Tokens are rendered as
 * React elements by the caller, so nothing is ever injected as raw HTML.
 */

export type TokenKind =
  | "plain"
  | "comment"
  | "string"
  | "number"
  | "keyword"
  | "builtin"
  | "operator";

export interface Token {
  kind: TokenKind;
  text: string;
}

const PYTHON_KEYWORDS = new Set([
  "and", "as", "assert", "async", "await", "break", "class", "continue", "def",
  "del", "elif", "else", "except", "finally", "for", "from", "global", "if",
  "import", "in", "is", "lambda", "nonlocal", "not", "or", "pass", "raise",
  "return", "try", "while", "with", "yield", "True", "False", "None",
]);

const PYTHON_BUILTINS = new Set([
  "abs", "all", "any", "bool", "dict", "enumerate", "filter", "float", "format",
  "int", "len", "list", "map", "max", "min", "open", "print", "range", "round",
  "set", "sorted", "str", "sum", "tuple", "type", "zip", "self", "pd", "np",
]);

const SQL_KEYWORDS = new Set([
  "select", "from", "where", "group", "by", "order", "having", "limit",
  "offset", "join", "inner", "left", "right", "full", "outer", "on", "as",
  "and", "or", "not", "in", "is", "null", "like", "between", "case", "when",
  "then", "else", "end", "distinct", "union", "all", "with", "insert", "into",
  "values", "update", "set", "delete", "create", "table", "view", "asc", "desc",
  "cast", "over", "partition",
]);

const SQL_BUILTINS = new Set([
  "count", "sum", "avg", "min", "max", "round", "coalesce", "substr", "length",
  "date", "strftime", "year", "month", "day", "abs", "ifnull", "row_number",
]);

/** Split one line into coloured tokens for the given language. */
export function tokenizeLine(line: string, language: string): Token[] {
  const sql = language === "sql";
  const keywords = sql ? SQL_KEYWORDS : PYTHON_KEYWORDS;
  const builtins = sql ? SQL_BUILTINS : PYTHON_BUILTINS;
  const tokens: Token[] = [];
  let i = 0;
  let plain = "";

  const flush = () => {
    if (plain) {
      tokens.push({ kind: "plain", text: plain });
      plain = "";
    }
  };

  while (i < line.length) {
    const rest = line.slice(i);

    // Comments run to end of line: # for Python, -- for SQL.
    const commentAt = sql ? rest.startsWith("--") : rest.startsWith("#");
    if (commentAt) {
      flush();
      tokens.push({ kind: "comment", text: rest });
      return tokens;
    }

    // Strings. Python triple quotes are treated as ordinary quotes here: a
    // multi-line string simply colours per visible line, which reads fine.
    const quote = rest[0];
    if (quote === '"' || quote === "'" || (sql && quote === "`")) {
      flush();
      let j = 1;
      while (j < rest.length) {
        if (rest[j] === "\\") {
          j += 2;
          continue;
        }
        if (rest[j] === quote) {
          j += 1;
          break;
        }
        j += 1;
      }
      tokens.push({ kind: "string", text: rest.slice(0, j) });
      i += j;
      continue;
    }

    // Numbers (including decimals and underscores).
    const num = /^\d[\d_]*(\.\d+)?/.exec(rest);
    if (num && !/[\w.]/.test(line[i - 1] ?? "")) {
      flush();
      tokens.push({ kind: "number", text: num[0] });
      i += num[0].length;
      continue;
    }

    // Words: keyword / builtin / plain identifier.
    const word = /^[A-Za-z_][\w]*/.exec(rest);
    if (word) {
      const text = word[0];
      const probe = sql ? text.toLowerCase() : text;
      flush();
      if (keywords.has(probe)) tokens.push({ kind: "keyword", text });
      else if (builtins.has(probe)) tokens.push({ kind: "builtin", text });
      else tokens.push({ kind: "plain", text });
      i += text.length;
      continue;
    }

    // Operators and punctuation get a muted tone.
    if (/[+\-*/%=<>!&|^~,;:.()[\]{}]/.test(rest[0])) {
      flush();
      tokens.push({ kind: "operator", text: rest[0] });
      i += 1;
      continue;
    }

    plain += rest[0];
    i += 1;
  }
  flush();
  return tokens;
}

/** Guess a language label when the backend did not send one. */
export function languageLabel(language: string | undefined): string {
  if (language === "sql") return "SQL";
  if (language === "python") return "Python";
  return language ? language.toUpperCase() : "TEXT";
}
