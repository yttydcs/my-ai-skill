// Explicit pi-only transport. No file, shell, service, model or library access.
import { Type } from "typebox";

const object = (fields: any) => Type.Object(fields, { additionalProperties: false });
const refs = JSON.parse(process.env.MEMORY_ANSWER_REFS || "[]");
const reads = JSON.parse(process.env.MEMORY_ANSWER_READS || "[]");
const sources = JSON.parse(process.env.MEMORY_ANSWER_SOURCES || "[]");
const sectionWindow = Number(process.env.MEMORY_ANSWER_SECTION_WINDOW || "0");
const links = JSON.parse(process.env.MEMORY_ANSWER_LINKS || "[]");
const targets = JSON.parse(process.env.MEMORY_ANSWER_TARGETS || "[]");
const claims = JSON.parse(process.env.MEMORY_ANSWER_CLAIMS || "[]");
const batch = Number(process.env.MEMORY_ANSWER_BATCH || "2");
const initialQueries = Number(process.env.MEMORY_ANSWER_INITIAL_QUERIES || "1");
const providerBudget = Number(process.env.MEMORY_ANSWER_PROVIDER_BUDGET || "16");
const queryLanguage = process.env.MEMORY_ANSWER_QUERY_LANGUAGE || "";
const queryScript = process.env.MEMORY_ANSWER_QUERY_SCRIPT || "";
const queryLiterals: string[] = JSON.parse(process.env.MEMORY_ANSWER_QUERY_LITERALS || "[]");
const permittedMethods: string[] = JSON.parse(process.env.MEMORY_ANSWER_METHODS || '["bm25","fts"]');
const reference = (values: string[]) => values.length ? Type.Union(values.map(x => Type.Literal(x))) : Type.String();
const searchFields: any = {operation:Type.Literal("search"), query:Type.String({description:(process.env.MEMORY_ANSWER_ROLE === "planner" ? "Short source subject/title phrase, not a concatenation of all conditions or alternative answers." : "Concrete missing-fact query.") + (queryLanguage ? " Render subject words in configured corpus language " + queryLanguage + "; preserve exact identifiers." : "") + (queryScript ? " Topic words must use the caller-selected " + queryScript + " script; only original quoted literals are exempt." : "")}),
  ...(process.env.MEMORY_ANSWER_ROLE === "planner" ? {} : {category:Type.Optional(Type.String()),categories:Type.Optional(Type.Array(Type.String(),{minItems:1,maxItems:16}))}),
  method:Type.Optional(Type.Union(permittedMethods.map(x=>Type.Literal(x)),{description:"Choose only a configured method. BM25 retrieves body-token candidates; optional title coverage reranks existing candidates, not an independent title index. FTS is conjunctive and suits a short literal identifier lookup where every term must occur. Do not use filenames or long translated sentences as FTS queries."})),
  limit:Type.Optional(Type.Integer({minimum:1,maximum:3})),
  object_revisions:Type.Optional(Type.Record(Type.String(),Type.String()))};
const navigation = sources.map(([ref, parts]: any[]) =>
  object({ operation: Type.Literal("read_source"), source_ref: Type.Literal(ref),
    part: sectionWindow ? reference(parts) : Type.Optional(reference(parts)) })
);
if (links.length) navigation.push(object({ operation: Type.Literal("follow_link"), link_ref: reference(links) }));
const request = Type.Union([
  object(searchFields),
  ...navigation,
  object({ operation: Type.Literal("capabilities") }),
  object({ operation: Type.Literal("index_status") })
]);
const claim = Type.Union([
  object({ type: Type.Literal("supported"), target: reference(targets), text: Type.String(),
    support: Type.Array(object({ evidence: reference(refs) }), { minItems: 1 }) }),
  ...(reads.length ? [object({ type: Type.Literal("unverified"), target: reference(targets), evidence: Type.Array(reference(reads), { minItems: 1 }) })] : [])
]);
const nextRead = object({ target: reference(targets), evidence: Type.Array(reference(refs), { minItems: 1 }),
  reason: Type.String(), requests: Type.Array(request, { minItems: 1, maxItems: batch }) });
const answer = object({action:Type.Literal("answer"),claims:Type.Array(claim,{minItems:1,maxItems:12}),
  ...(process.env.MEMORY_ANSWER_READ_CLOSED === "1" ? {} : {next_read:Type.Optional(nextRead)})});
const readerDecision = !navigation.length || process.env.MEMORY_ANSWER_READ_CLOSED === "1" ? answer : Type.Union([
  answer,object({action:Type.Literal("read"),requests:Type.Array(Type.Union(navigation),{minItems:1,maxItems:batch})})
]);
const schemas: any = {
  reader: object({decision:readerDecision}),
  reviewer: object({ approved: Type.Boolean(), live_targets: Type.Array(reference(targets)), unbounded_absence_claims: Type.Array(Type.Integer({minimum:0})), issues: Type.Array(object({ claim_index: Type.Integer(), reason: Type.String() })),
    claim_checks: object(Object.fromEntries(claims.map((ref: string) => [ref, object({source_supported:Type.Boolean({description:"Does the cited actual evidence entail every assertion, with its conditions and date?"}), target_relevant:Type.Boolean({description:"Does the whole claim answer or directly clarify the frozen request, without unrelated sibling operations?"}), scope_consistent:Type.Boolean({description:"Match actors, quantifiers and negation: a check delegated to the parent system's own component does not mean that the parent is uninvolved."})})]))),
    target_checks:object(Object.fromEntries(targets.map((ref:string)=>[ref,object({missing_conditions:Type.Array(Type.String(),{description:"Material conditions, state distinctions or failure outcomes in the pertinent source sections that the answer omits; not unrelated audit details."}),complete:Type.Boolean({description:"True only after checking the target against the pertinent source conditions, not merely the truth of the written claims."})})]))),
    ...(process.env.MEMORY_ANSWER_READ_CLOSED === "1" ? {} : {next_read: Type.Optional(nextRead)}) })
};
schemas.planner = object({
  targets: Type.Array(object({ id: Type.String(), quote: Type.String({description:"Contiguous factual question from the user; output instructions about format, citations or uncertainty are constraints, not factual targets."}),context_quote:Type.String({description:"Verbatim subject/action anchor from the original question, retaining antecedents of dependent clauses."}),
    requires_live: Type.Boolean({ description: "True for requested current availability or behavior of the selected service, including named methods/operations; false for historical records or normative domain rules." }),
    requires_corpus: Type.Boolean() }), { minItems: 1, maxItems: 12 }),
  decision:Type.Union([
    object({action:Type.Literal("read"),requests:Type.Array(request,{minItems:1,maxItems:batch})}),
    object({action:Type.Literal("answer"),claims:Type.Array(claim,{minItems:1,maxItems:12})})
  ])
});

export default function(pi: any) {
  const schema = schemas[process.env.MEMORY_ANSWER_ROLE || ""];
  if (!schema) throw new Error("Explicit answer role required");
  // OpenAI-compatible function payloads support requiring this sole data-return
  // tool. Select by protocol shape, never provider name or question content.
  let providerRequests = 0;
  pi.on("before_provider_request", (event: any) => {
    if (providerRequests >= providerBudget) process.exit(75);
    providerRequests++;
    const payload = event.payload;
    const tools = payload?.tools;
    if (Array.isArray(tools) && tools.length === 1 && tools[0]?.type === "function" && tools[0]?.function?.name === "structured_reply") {
      process.stderr.write(JSON.stringify({ memory_answer_request: { forced_tool: true } }) + "\n");
      return { ...payload, tool_choice: { type: "function", function: { name: "structured_reply" } } };
    }
    process.stderr.write(JSON.stringify({ memory_answer_request: { forced_tool: false } }) + "\n");
  });
  pi.registerTool({
    name: "structured_reply", label: "Submit result", description: "Submit once using the required schema; returns data to the parent only.", parameters: schema,
    async execute(_id: any, params: any) {
      if (process.env.MEMORY_ANSWER_ROLE === "planner") params={...params.decision,targets:params.targets};
      else if (process.env.MEMORY_ANSWER_ROLE === "reader") params=params.decision;
      if (queryScript === "latin") {
        const requests = [...(params.requests || []), ...(params.next_read?.requests || [])];
        for (const request of requests) {
          if (request.operation !== "search") continue;
          let subject = request.query;
          for (const literal of queryLiterals) if (literal) subject = subject.split(literal).join("");
          if ([...subject].some(c => /\p{Letter}/u.test(c) && !/\p{Script=Latin}/u.test(c)))
            throw new Error("The caller selected Latin-script discovery" + (queryLanguage ? " in " + queryLanguage : "") + ". Render the source subject in that script; retain only original quoted literals unchanged. No storage request has executed.");
        }
      }
      if (process.env.MEMORY_ANSWER_ROLE === "planner" && Array.isArray(params.requests) && params.requests.filter((r: any) => r.operation === "search").length > initialQueries)
        throw new Error("Initial discovery permits " + initialQueries + " query: locate the named source first, then read its conditions. Metadata reads do not count.");
      if (params.action === "read" && (!Array.isArray(params.requests) || params.requests.length < 1 || params.requests.length > batch))
        throw new Error("action read requires 1.." + batch + " requests; use action answer with claims for a draft answer.");
      if (params.action === "answer" && (!Array.isArray(params.claims) || !params.claims.length))
        throw new Error("action answer requires claims; use action read with requests to navigate an observed source.");
      process.stdout.write(JSON.stringify({ memory_answer_submission: params }) + "\n");
      return await new Promise<never>(() => setTimeout(() => process.exit(73), 25));
    }
  });
}
