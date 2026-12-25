import { writeFile } from "node:fs/promises";
import { fetchTestAreas } from "../src/lib/test-areas";

async function main() {
  const areas = await fetchTestAreas().catch((error) => {
    console.warn("Keeping the checked-in Buildkite snapshot after refresh failure", error);
    return null;
  });
  if (!areas) return;

  await writeFile(
    "src/lib/test-areas.snapshot.json",
    "[\n" + areas.map((area) => JSON.stringify(area)).join(",\n") + "\n]\n",
  );
  console.log(`Saved ${areas.length} Buildkite test areas`);
}

void main();
