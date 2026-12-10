#import ...

starting_password=input("what is your passwort for this manager?:  ")

mode=input("willst du ein passwort hinzufügen(h), alle ansehen(v) oder beenden(q)")

def view():
    pass
def hinzufuegen():
    with open("password.txt","a"):
        name=input("wie soll der name/ die seite für dein Passwort heißen?: ")
        passwort=input("was ist dein passwort für diese Seite?:")
        
while True:
    if mode=="q":
        break
    elif mode=="v":
        view()
    else:
        hinzufuegen()
    
    
                        
