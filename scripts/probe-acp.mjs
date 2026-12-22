import { openRuntime } from "../agent/runtime.mjs";
const timer = setTimeout(() => {
  console.error("ACP initialization timed out.");
  process.exit(1);
}, 90000);
try {
  const r = await openRuntime();
  console.log(
    JSON.stringify(
      {
        initialized: true,
        agent: r.init.agentInfo,
        capabilities: r.init.agentCapabilities,
        options: r.options.map((x) => ({
          id: x.id,
          category: x.category,
          currentValue: x.currentValue,
        })),
      },
      null,
      2,
    ),
  );
  r.close();
} finally {
  clearTimeout(timer);
}
