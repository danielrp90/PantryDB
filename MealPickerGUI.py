import tkinter as tk

# List of dictionaries
data = [{'Chuck Roast': [('Chuck Roast Chili', {'url':'https://www.allrecipes.com/recipe/270631/chuck-roast-chili/', 'found': ['tomato paste'], 'missing': ['chuck roast', 'olive oil', 'apple cider vinegar', 'onion', 'green bell peppers', 'chickenstock', 'water', 'tomatoes', 'black beans', 'light red kidney beans', 'dark red kidney beans','brown sugar', 'chili powder', 'barbecue sauce','ketchup', 'minced garlic', 'ground cumin', 'hot sauce Valentina', 'mustard', 'Worcestershire sauce', 'salt'], 'score': 0.045454545454545456}),('Mexican Shredded Chuck Roast', {'url': 'https://www.allrecipes.com/recipe/270634/mexican-shredded-chuck-roast/', 'found': [], 'missing': ['beef chuck roast', 'salt', 'ground black pepper','grapeseed oil', 'onion', 'cloves garlic minced', 'beef broth', 'Mexican guajillo red chile cooking sauce Herdez', 'bay leaves'], 'score': 0.0}), ('Pressure Cooker Chuck Roast with Veggies andGravy', {'url': 'https://www.allrecipes.com/recipe/266179/pressure-cooker-chuck-roast-with-veggies-and-gravy/', 'found': [], 'missing': ['condensed cream of celery soup', 'dry beef stew seasoning mix', 'boneless beef chuck roast', 'beef broth', 'yellow onion', 'baby bella mushrooms', 'baby red potatoes', 'baby carrots'], 'score': 0.0})]}, {'Chicken Breast': [('Chicken Parmesan', {'url': 'https://www.allrecipes.com/recipe/223042/chicken-parmesan/', 'found': [], 'missing': ['skinless boneless chicken breast halves', 'salt','freshly ground black pepper', 'eggs', 'panko bread crumbs needed', 'grated Parmesan cheese', 'allpurpose flour if needed', 'olive oil for frying needed', 'prepared tomato sauce', 'fresh mozzarella cut into small cubes', 'fresh basil', 'grated provolone cheese', 'olive oil'], 'score': 0.0}), ("Chef John's Chicken Kiev", {'url': 'https://www.allrecipes.com/recipe/236703/chef-johns-chicken-kiev/', 'found': [], 'missing': ['clovesgarlic minced', 'pinch salt', 'fresh flatleaf parsley', 'unsalted butter', 'skinless boneless chicken breast halves pounded inch thickness', 'salt', 'pepper', 'allpurpose flour', 'salt', 'eggs beaten', 'panko bread crumbs', 'pinch cayennepepper', 'vegetable oil for frying needed'], 'score': 0.0}), ('Simple Baked Chicken Breasts', {'url': 'https://www.allrecipes.com/recipe/240208/simple-baked-chicken-breasts/', 'found': [], 'missing': ['skinless boneless chicken breast halves', 'olive oil', 'coarse sea salt', 'pinch Creole seasoning Tony Chacheres', 'chicken broth'], 'score': 0.0})]}]

class App:
    def __init__(self, root):
        self.root = root
        self.data_index = 0
        self.display_data()

    def display_data(self):
        if self.data_index < len(data):
            main_dict = data[self.data_index]
            title = list(main_dict.keys())[0]
            self.title_label = tk.Label(self.root, text=title)
            self.title_label.pack()

            for i, (sub_dict_title, sub_dict) in enumerate(main_dict[title]):
                button_text = f"{sub_dict_title} - Score: {sub_dict['score']}"
                button = tk.Button(self.root, text=button_text, command=lambda x=sub_dict: self.select_sub_dict(x))
                button.pack()
        else:
            self.root.destroy()

    def select_sub_dict(self, sub_dict):
        print(sub_dict)
        self.title_label.destroy()
        for widget in self.root.winfo_children():
            widget.destroy()
        self.data_index += 1
        self.display_data()

if __name__ == '__main__':
    root = tk.Tk()
    app = App(root)
    root.mainloop()