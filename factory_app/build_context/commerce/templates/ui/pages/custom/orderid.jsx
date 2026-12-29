import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";
import { SurfaceCard } from "@mozaiks/chat-ui/ui";
import { moduleAction } from "../../lib/moduleApi.js";

function OrderSummary({ orderId }) {
  const [summary, setSummary] = useState(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    moduleAction("commerce", "get_order_summary", { order_id: orderId }, {}, { signal })
      .then(result => {
        if (signal.aborted) return;
        if (result?.allowed === true) setSummary(result);
        else setFailed(true);
      })
      .catch(() => {
        if (!signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [orderId]);

  if (failed) return <p role="alert">This order is unavailable. Return to Orders and try again.</p>;
  if (!summary) return <p role="status">Loading order…</p>;
  return (
    <SurfaceCard title="Items">
      <ul className="divide-y divide-border">
        {summary.items.map((item, index) => (
          <li key={index} className="flex justify-between gap-4 py-2">
            <span className="min-w-0 break-words">{item.title}</span>
            <span>×{item.quantity}</span>
          </li>
        ))}
      </ul>
      <dl className="mt-4 grid grid-cols-2 gap-2">
        <dt>Total</dt><dd>{summary.total_display}</dd>
        <dt>Status</dt><dd className="capitalize">{summary.status.replaceAll("_", " ")}</dd>
        <dt>Fulfillment</dt><dd className="capitalize">{summary.fulfillment.replaceAll("_", " ")}</dd>
      </dl>
    </SurfaceCard>
  );
}

export default function CommerceOrderDetail() {
  const { orderId } = useParams();
  return (
    <main className="mx-auto max-w-2xl space-y-4 p-4 text-foreground">
      <Link to="/orders" className="text-primary underline">Back to Orders</Link>
      <h1 className="text-2xl font-heading">Order details</h1>
      <OrderSummary key={orderId} orderId={orderId} />
    </main>
  );
}
