export default {
  input: "./schema/openapi.json",
  output: {
    path: "./generated",
  },
  plugins: ["@hey-api/typescript"],
};
