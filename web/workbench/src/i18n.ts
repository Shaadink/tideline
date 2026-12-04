// Translation, and the direction that comes with it.
//
// Arabic is not a translation exercise here: it is the first-language of several of the markets
// this product is for, and a right-to-left layout that is an afterthought is worse than none. So
// the document's `dir` and `lang` are set from the active language in one place, and every string
// in the UI comes from these files - there is no English fallback hard-coded in a component,
// because that is how an untranslated screen ships without anyone noticing.

import i18next from "i18next";
import { initReactI18next } from "react-i18next";

import ar from "./locales/ar.json";
import en from "./locales/en.json";

export const LANGUAGES = ["en", "ar"] as const;
export type Language = (typeof LANGUAGES)[number];

const STORAGE_KEY = "tideline.lang";

export function isLanguage(value: string): value is Language {
  return (LANGUAGES as readonly string[]).includes(value);
}

function initial(): Language {
  const stored = localStorage.getItem(STORAGE_KEY);
  if (stored !== null && isLanguage(stored)) {
    return stored;
  }
  const preferred = navigator.language.slice(0, 2);
  return isLanguage(preferred) ? preferred : "en";
}

export function applyDirection(language: Language): void {
  const root = document.documentElement;
  root.lang = language;
  root.dir = language === "ar" ? "rtl" : "ltr";
}

export async function setLanguage(language: Language): Promise<void> {
  localStorage.setItem(STORAGE_KEY, language);
  await i18next.changeLanguage(language);
  applyDirection(language);
}

export async function startI18n(): Promise<void> {
  const language = initial();
  await i18next.use(initReactI18next).init({
    resources: { en: { translation: en }, ar: { translation: ar } },
    lng: language,
    fallbackLng: "en",
    interpolation: { escapeValue: false },
    returnNull: false,
  });
  applyDirection(language);
}

export default i18next;
