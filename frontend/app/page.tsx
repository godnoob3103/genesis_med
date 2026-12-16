import { connection } from "next/server";
import { Workbench } from "../components/workbench";

export default async function Page() {
  await connection();
  return (
    <Workbench
      source={
        process.env["GENESIS_MED_SOURCE_LABEL"] ??
        "Research service; provenance available after selection"
      }
    />
  );
}
