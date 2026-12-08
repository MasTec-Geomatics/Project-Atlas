// Settings Vite copies into the app at build time. Only names starting with VITE_ are copied.
interface ImportMetaEnv {
  // The release version such as 0.1.1. Set by the release build; missing in dev and tests.
  readonly VITE_APP_VERSION?: string;
}

interface ImportMeta {
  readonly env: ImportMetaEnv;
}
