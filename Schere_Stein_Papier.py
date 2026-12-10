
import random


def willkommen():
    name = input("Willkommen! Wie ist dein Name?: ")
    print(f"\n\n\nWillkommen {name}!! Zum Spiel Schere, Stein, Papier!")
    print("Hier sind die Regeln:")
    print("Schere schlägt Papier, Papier schlägt Stein, Stein schlägt Schere.")
    print("Viel Spaß beim Spielen!")
    return name


name = willkommen()


def schiedsrichter(spieler_wahl, computer_wahl):
    if spieler_wahl == computer_wahl:
        print(f"Unentschieden!! Beide haben {computer_wahl} gewählt.")
        return 0, 0

    elif (
        (spieler_wahl == "schere" and computer_wahl == "papier")
        or (spieler_wahl == "stein" and computer_wahl == "schere")
        or (spieler_wahl == "papier" and computer_wahl == "stein")
    ):
        print(f"Jaaa, du hast gewonnen! Der Computer hatte {computer_wahl}.")
        return 1, 0

    else:
        print(f"Du hast verloren :( Der Computer hatte {computer_wahl}.")
        return 0, 1


def spiel():
    nutzer_siege = 0
    computer_siege = 0

    while True:
        try:
            runden = int(input("Wie viele Runden möchtest du spielen?: "))
            if runden > 0:
                break
            print("Bitte gib eine Zahl größer als 0 ein.")
        except ValueError:
            print("Bitte gib eine gültige Zahl ein.")

    moeglichkeiten = ["schere", "stein", "papier"]

    for i in range(runden):
        print(f"\nRunde {i + 1}")

        computer_wahl = random.choice(moeglichkeiten)

        while True:
            spieler_wahl = input(
                "Ok, du bist jetzt gefragt!\n"
                "Wähle Schere, Stein oder Papier: "
            ).strip().lower()

            if spieler_wahl in moeglichkeiten:
                break
            else:
                print("Sorry, du hast dich vertan. Gib Schere, Papier oder Stein ein.")

        nutzer_punkte, computer_punkte = schiedsrichter(
            spieler_wahl, computer_wahl
        )

        nutzer_siege += nutzer_punkte
        computer_siege += computer_punkte

    unentschieden = runden - nutzer_siege - computer_siege

    print(f"\nWOW {name}, du hast insgesamt {runden} Runden gespielt!")
    print(f"Davon hast du {nutzer_siege} mal gewonnen.")
    print(f"Der Computer hat {computer_siege} mal gewonnen.")
    print(f"Unentschieden: {unentschieden}")


def ende():
    nochmal = input(
        "\nWillst du noch eine Runde spielen? (y/n): "
    ).strip().lower()

    if nochmal == "y":
        spiel()
        ende()
    else:
        print("Alles klar, dann bis dahin! Tschüss!")


spiel()
ende()
