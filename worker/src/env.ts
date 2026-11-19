import path from "node:path";

import { config } from "dotenv";

config({ path: path.resolve(__dirname, "../../.env") });
config({ path: path.resolve(__dirname, "../.env") });

function aliasEnv(canonical: string, ...aliases: string[]): void {
  if (process.env[canonical]?.trim()) {
    return;
  }
  for (const name of aliases) {
    const value = process.env[name]?.trim();
    if (value) {
      process.env[canonical] = value;
      return;
    }
  }
}

aliasEnv("SUPABASE_URL", "NEXT_PUBLIC_SUPABASE_URL");
aliasEnv("SUPABASE_KEY", "SUPABASE_SERVICE_ROLE_KEY");
