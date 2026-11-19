// Explicit pi-only transport. No file, shell, service, model or library access.
import { Type } from "typebox";

const object = (fields: any) => Type.Object(fields, { additionalProperties: false });
const refs = JSON.parse(process.env.MEMORY_ANSWER_REFS || "[]");
const reads = JSON.parse(process.env.MEMORY_ANSWER_READS || "[]");
const reference = (values: string[]) => values.length ? Type.Union(values.map(x => Type.Literal(x))) : Type.String();
const request = Type.Union([
  object({ operation: Type.Literal("search"), query: Type.String(), category: Type.Optional(Type.String()),
    method: Type.Optional(Type.Union([Type.Literal("bm25"),Type.Literal("fts")])),
    limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 3 })),
    object_revisions: Type.Optional(Type.Record(Type.String(), Type.String())) }),
  object({ operation: Type.Literal("sections"), object_id: Type.String(), revision: Type.String(),
    offset: Type.Optional(Type.Integer({ minimum: 0 })), limit: Type.Optional(Type.Integer({ minimum: 1, maximum: 3 })) }),
  object({ operation: Type.Literal("capabilities") }),
  object({ operation: Type.Literal("index_status") })
]);
const claim = Type.Union([
  object({ type: Type.Literal("supported"), target: Type.String(), text: Type.String(),
    support: Type.Array(object({ evidence: reference(refs) }), { minItems: 1 }) }),
  object({ type: Type.Literal("unverified"), target: Type.String(), evidence: Type.Array(reference(reads), { minItems: 1 }) })
]);
const nextRead = object({ target: Type.String(), evidence: Type.Array(reference(refs), { minItems: 1 }),
  reason: Type.String(), requests: Type.Array(request, { minItems: 1 }) });
const schemas: any = {
  reader: object({ action: Type.Literal("answer"),
    next_read: Type.Optional(nextRead),
    claims: Type.Array(claim, { minItems: 1, maxItems: 12 }) }),
  reviewer: object({ approved: Type.Boolean(), live_targets: Type.Array(Type.String()), unbounded_absence_claims: Type.Array(Type.Integer({minimum:0})), issues: Type.Array(object({ claim_index: Type.Integer(), reason: Type.String() })),
    next_read: Type.Optional(nextRead) })
};
schemas.planner = object({
  action: Type.Union([Type.Literal("read"), Type.Literal("answer")]),
  targets: Type.Array(object({ id: Type.String(), quote: Type.String(),
    requires_live: Type.Boolean({ description: "True for requested current availability or behavior of the selected service, including named methods/operations; false for historical records or normative domain rules." }),
    requires_corpus: Type.Boolean() }), { minItems: 1, maxItems: 12 }),
  requests: Type.Optional(Type.Array(request, { minItems: 1 })),
  claims: Type.Optional(Type.Array(claim, { minItems: 1, maxItems: 12 }))
});
if (process.env.MEMORY_ANSWER_READ_CLOSED === "1") {
  schemas.reader = object({ action: Type.Literal("answer"), claims: Type.Array(claim, { minItems: 1, maxItems: 12 }) });
}

export default function(pi: any) {
  const schema = schemas[process.env.MEMORY_ANSWER_ROLE || ""];
  if (!schema) throw new Error("Explicit answer role required");
  // OpenAI-compatible function payloads support requiring this sole data-return
  // tool. Select by protocol shape, never provider name or question content.
  pi.on("before_provider_request", (event: any) => {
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
      process.stdout.write(JSON.stringify({ memory_answer_submission: params }) + "\n");
      return await new Promise<never>(() => setTimeout(() => process.exit(73), 25));
    }
  });
}
