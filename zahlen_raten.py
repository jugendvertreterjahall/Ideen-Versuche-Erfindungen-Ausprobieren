
import random


def begruessung():
    print("Willkommen! Schön, dass du da bist. Lass uns ein Zahlenratespiel spielen.")

    while True:
        name_spieler = input("Sag mir doch mal deinen Namen: ").strip()

        if name_spieler:
            return name_spieler

        print("Bitte gib einen Namen ein.")


def spiel_start(name_spieler):
    print("Das Ziel ist es, die gleiche Zahl wie der Computer zu erraten.")

    while True:
        try:
            n_runden = int(input(
                f"{name_spieler}, wie viele Runden möchtest du spielen?: "
            ))

            zahlenbereich_input = int(input(
                "Wie groß soll der Zahlenbereich sein?: "
            ))

            if n_runden <= 0 or zahlenbereich_input <= 0:
                print("Beide Werte müssen größer als 0 sein.")
                continue

            break

        except ValueError:
            print("Du musst eine gültige Ganzzahl eingeben.")

    zahlenliste = list(range(zahlenbereich_input + 1))

    return n_runden, zahlenliste


def spielen(zahlenliste):
    while True:
        try:
            m_wahl = int(input(
                f"Okay, wähle eine dieser Zahlen: {zahlenliste}: "
            ))

            if m_wahl not in zahlenliste:
                print("Wähle eine der dir gegebenen Zahlen aus.")
                continue

            break

        except ValueError:
            print("Du musst eine gültige Ganzzahl eingeben.")

    c_wahl = random.choice(zahlenliste)

    return m_wahl, c_wahl


def schiedsrichter(m_wahl, c_wahl, siege_computer, siege_mensch):

    if m_wahl == c_wahl:
        print("Gewonnen!!!")
        siege_mensch += 1

    else:
        diff = abs(c_wahl - m_wahl)
        print(f"Ahh, Mist! Du hast dich um {diff} verschätzt!")
        print(f"Der Computer hatte die Zahl {c_wahl}.")
        siege_computer += 1

    return siege_mensch, siege_computer


def ergebnis_anzeigen(n_runden, siege_mensch, siege_computer):
    print("\n--- ENDERGEBNIS ---")
    print(f"Du hast insgesamt {n_runden} Runden gespielt.")
    print(f"Davon hast du {siege_mensch} gewonnen.")
    print(f"Der Computer hat {siege_computer} gewonnen.")


# PROGRAMMSTART

name_spieler = begruessung()

n_runden, zahlenliste = spiel_start(name_spieler)

siege_computer = 0
siege_mensch = 0

print("\nAlles klar, dann fangen wir an. Viel Glück beim Raten!")

for a in range(n_runden):
    print(f"\n--- Runde {a + 1} von {n_runden} ---")

    m_wahl, c_wahl = spielen(zahlenliste)

    siege_mensch, siege_computer = schiedsrichter(
        m_wahl,
        c_wahl,
        siege_computer,
        siege_mensch
    )

ergebnis_anzeigen(n_runden, siege_mensch, siege_computer)
