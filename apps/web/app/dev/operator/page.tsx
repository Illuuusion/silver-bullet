import { notFound } from "next/navigation";
import OperatorHome from "./operator-home";

export default function OperatorPage() {
  if (process.env.NODE_ENV !== "development") notFound();
  return <OperatorHome />;
}
