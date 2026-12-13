__RELOAD_PROMPT__
showShellReload();

// A cached legacy entry point may import any of these names. Link its module
// graph so this prompt can run, then leave the dependent modules unevaluated.
const unavailable = undefined;
export {
  unavailable as acceptLegacy, unavailable as downloadText, unavailable as imported,
  unavailable as identity, unavailable as parseLegacy, unavailable as readLegacy,
  unavailable as recordImport, unavailable as reviewLegacy, unavailable as scopeFor,
  unavailable as voice,
};
await new Promise(() => {});
