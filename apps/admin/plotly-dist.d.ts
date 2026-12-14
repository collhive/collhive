// Type declaration for plotly.js-dist-min
// The package bundles the same API as plotly.js but does not ship its own .d.ts.
// We re-export the types from @types/plotly.js which covers the same surface.
declare module "plotly.js-dist-min" {
  import * as Plotly from "plotly.js";
  export default Plotly;
}
