import { createContext, useContext } from 'react';

export const ViewContext = createContext<(view: string) => void>(() => {});
export const useSetView = () => useContext(ViewContext);
