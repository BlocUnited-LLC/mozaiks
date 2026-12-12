/**
 * @mozaiks/chat-ui — App UI base component layer (Layer 4)
 *
 * Internal Tailwind + Radix UI components. This layer is NEVER referenced
 * by agents, page schemas, or app definitions. It exists only to provide
 * accessible, styled building blocks consumed by the Mozaiks primitives layer.
 *
 * Each component lives at ./components/{name}.jsx. Primitives that need a
 * component this index does not re-export import that file directly.
 *
 * Agents NEVER import from this path. The primitives layer (../primitives/) is
 * the only caller.
 */

export { Button } from './components/button.jsx';
export { Card } from './components/card.jsx';
export { Table, TableHeader, TableBody, TableRow, TableHead, TableCell, TableCaption } from './components/table.jsx';
export { Dialog, DialogContent } from './components/dialog.jsx';
export { Input } from './components/input.jsx';
export { Select } from './components/select.jsx';
export { Badge } from './components/badge.jsx';
export { Alert } from './components/alert.jsx';
export { Progress } from './components/progress.jsx';
export { Skeleton } from './components/skeleton.jsx';
