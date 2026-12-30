/**
 * The D-13 bridge process CLI entry: one JSON-RPC request per stdin
 * line, one JSON response/notification per stdout line.
 */

import { main } from "./bridge-process.ts";

main();
