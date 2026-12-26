import { Client } from "@modelcontextprotocol/sdk/client/index.js";
import { StreamableHTTPClientTransport } from "@modelcontextprotocol/sdk/client/streamableHttp.js";
import assert from "node:assert/strict";
const root = new URL(process.env.BASE || "http://127.0.0.1:8000");
assert(root.protocol === "https:" || ["localhost","127.0.0.1"].includes(root.hostname));
const url = new URL("/mcp",root);
const clients=[];
async function customer(){
  const response = await fetch(new URL("/api/eval/token",root), {
    method:"POST",headers:{"Content-Type":"application/json"},
    body:JSON.stringify({city:"Bengaluru",diet:"veg",allergens:["peanut"],budget:800})
  });
  assert(response.ok);
  const {token}=await response.json();
  const c=new Client({name:"twiggy-reviewer",version:"1.0.0"});
  await c.connect(new StreamableHTTPClientTransport(url,{requestInit:{headers:{Authorization:"Bearer "+token}}}));
  clients.push(c);
  return c;
}
async function invoke(c,name,args={}){
  const r=await c.callTool({name,arguments:args});
  assert(!r.isError && r.structuredContent);
  return r.structuredContent;
}
try{
  const a=await customer(),b=await customer();
  const {tools}=await a.listTools();
  for(const n of ["search_restaurants","get_menu","view_cart","add_to_cart","revise_cart","preview_order","place_order","track_order","cancel_order"]){
    const t=tools.find(t=>t.name===n);
    assert(t?.inputSchema && t?.outputSchema);
  }
  const line={D0001:1};
  assert.equal((await invoke(a,"revise_cart",{expected:{},desired:line})).total,343);
  assert.equal((await invoke(b,"view_cart")).total,0);
  const id=(await invoke(a,"preview_order")).confirmation_id;
  assert(id);
  assert.equal((await invoke(a,"revise_cart",{expected:line,desired:{D0001:1,D0010:1}})).error_code,"ALLERGEN");
  assert.equal((await invoke(a,"view_cart")).total,343);
  // Simulated customer approves the unchanged, previously displayed basket.
  const order=await invoke(a,"place_order",{confirmation_id:id});
  assert.equal(order.total,343);
  assert.equal((await invoke(a,"place_order",{confirmation_id:id})).ok,false);
  assert.equal((await invoke(b,"track_order",{order_id:order.order_id})).ok,false);
  assert.equal((await invoke(a,"cancel_order",{order_id:order.order_id})).status,"CANCELLED");
  console.log("JS SDK passed discovery, isolation, atomic rejection, checkout, replay and cancellation.");
} finally {await Promise.allSettled(clients.map(c=>c.close()));}
