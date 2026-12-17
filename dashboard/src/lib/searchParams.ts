/** An update of the address that sets one parameter, or takes it out where there is no value, and keeps the rest. */
export function withParam(name: string, value: string) {
  return (previous: URLSearchParams): URLSearchParams => {
    const next = new URLSearchParams(previous);
    if (value) next.set(name, value);
    else next.delete(name);
    return next;
  };
}
