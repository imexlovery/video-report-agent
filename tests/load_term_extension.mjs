// Resolve the dependencies from the installed Pi, including npm's hoisted layout.
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

const fromPi = createRequire(process.env.TERM_TEST_PI_ENTRY);
const { createJiti } = await import(pathToFileURL(fromPi.resolve("jiti")));
const jiti = createJiti(import.meta.url, {
  moduleCache: false,
  alias: { typebox: fromPi.resolve("typebox") },
});
export default await jiti.import(process.env.TERM_TEST_EXTENSION);
