import {useRef, useState} from 'react';

/** A monotonic token. Cleanup and a newer request both advance it, so late responses are ignored. */
export function useGeneration() {
  const generation = useRef(0);
  return {
    bump() {
      generation.current += 1;
    },
    token() {
      return generation.current;
    },
    matches(token: number) {
      return token === generation.current;
    },
  };
}

/** List pages remember which generation produced the current first page. */
export function useListGeneration() {
  const requests = useGeneration();
  const [accepted, setAccepted] = useState(-1);
  return {
    ...requests,
    accepted,
    reset() {
      requests.bump();
      setAccepted(-1);
    },
    accept() {
      setAccepted(requests.token());
    },
  };
}
