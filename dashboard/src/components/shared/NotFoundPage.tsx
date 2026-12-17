import { Link, useLocation } from 'react-router-dom';
import { FileQuestion } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { useT } from '@/i18n';

/** What an address no route matches shows, instead of an empty page. */
export function NotFoundPage() {
  const t = useT();
  const { pathname } = useLocation();
  return (
    <div className="flex flex-col items-center gap-3 py-16 text-center">
      <FileQuestion className="h-12 w-12 text-muted-foreground/40" />
      <h2 className="text-lg font-semibold">{t.notFound.title}</h2>
      <p className="max-w-md break-words text-sm text-muted-foreground">{t.notFound.hint(pathname)}</p>
      <Button variant="outline" nativeButton={false} render={<Link to="/" />}>{t.notFound.back}</Button>
    </div>
  );
}
